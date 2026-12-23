import { create } from 'zustand';
import type {
  MissingNodeSummary,
  PopoutListSortBy,
  PopoutListStatusFilter,
  PopoutTreeFolder,
  PopoutTreeGroupBy,
  PopoutTreeNode,
  PopoutTreePayload,
  PopoutTreeViewMode,
  TreeNavEntry,
} from './types';

export const POPOUT_TREE_PREFS_KEY = 'fiberbrowser_popout_tree_prefs';

const VALID_VIEWS: readonly PopoutTreeViewMode[] = ['tree', 'folders', 'columns', 'list'];
const VALID_GROUPS: readonly PopoutTreeGroupBy[] = ['window', 'dataset', 'folders', 'none'];

export function isPopoutTreeViewMode(v: unknown): v is PopoutTreeViewMode {
  return typeof v === 'string' && (VALID_VIEWS as readonly string[]).includes(v);
}

export function isPopoutTreeGroupBy(v: unknown): v is PopoutTreeGroupBy {
  return typeof v === 'string' && (VALID_GROUPS as readonly string[]).includes(v);
}

export function loadTreePrefs(): { viewMode: PopoutTreeViewMode; groupBy: PopoutTreeGroupBy } {
  try {
    const raw = localStorage.getItem(POPOUT_TREE_PREFS_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as Record<string, unknown>;
      return {
        viewMode: isPopoutTreeViewMode(parsed.viewMode) ? parsed.viewMode : 'tree',
        groupBy: isPopoutTreeGroupBy(parsed.groupBy) ? parsed.groupBy : 'window',
      };
    }
  } catch { /* storage blocked or invalid */ }
  return { viewMode: 'tree', groupBy: 'window' };
}

function saveTreePrefs(viewMode: PopoutTreeViewMode, groupBy: PopoutTreeGroupBy): void {
  try {
    localStorage.setItem(POPOUT_TREE_PREFS_KEY, JSON.stringify({ viewMode, groupBy }));
  } catch { /* storage blocked */ }
}

export interface TrimBannerState {
  message: string;
  datasets: number;
  reads: number;
  cacheBytes: number;
  canUndo: boolean;
}

export interface ImportWarningsState {
  warnings: string[];
  totalMissing: number;
  missingByNode: Record<string, MissingNodeSummary>;
}

export interface PopoutTreeStoreState {
  nodes: Record<string, PopoutTreeNode>;
  nodeOrder: string[];
  folders: PopoutTreeFolder[];
  windowNames: Record<string, string>;
  totalCacheBytes: number;
  canUndo: boolean;
  canRedo: boolean;
  undoLabel: string | null;
  redoLabel: string | null;
  hydrated: boolean;
  workspaceEpoch: number;
  loading: boolean;
  error: string | null;

  viewMode: PopoutTreeViewMode;
  groupBy: PopoutTreeGroupBy;
  selectedNodeIds: Set<string>;
  columnsPath: string[];
  searchQuery: string;
  statusFilter: PopoutListStatusFilter;
  sortBy: PopoutListSortBy;

  navHistory: TreeNavEntry[];
  navIndex: number;

  trimBanner: TrimBannerState | null;
  importWarnings: ImportWarningsState | null;

  applyServerTree: (payload: PopoutTreePayload) => void;
  resetTree: () => void;
  setViewMode: (view: PopoutTreeViewMode) => void;
  setGroupBy: (groupBy: PopoutTreeGroupBy) => void;
  toggleSelectNodes: (nodeIds: string[]) => void;
  setSelectedNodeIds: (nodeIds: Iterable<string>) => void;
  clearSelection: () => void;
  setColumnsPath: (path: string[]) => void;
  setSearchQuery: (q: string) => void;
  setStatusFilter: (f: PopoutListStatusFilter) => void;
  setSortBy: (s: PopoutListSortBy) => void;
  setError: (err: string | null) => void;
  setTrimBanner: (banner: TrimBannerState | null) => void;
  setImportWarnings: (warn: ImportWarningsState | null) => void;
  recordNavigation: (prevActiveIds: string[], prevLabel: string, nextActiveIds: string[], nextLabel: string) => void;
  pruneNavHistory: (validIds: ReadonlySet<string>) => void;
  setNavIndex: (index: number) => void;
  resetNav: () => void;
}

const initialPrefs = loadTreePrefs();

const sameIds = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && a.every((v, i) => v === b[i]);

export const usePopoutTreeStore = create<PopoutTreeStoreState>((set, get) => ({
  nodes: {},
  nodeOrder: [],
  folders: [],
  windowNames: {},
  totalCacheBytes: 0,
  canUndo: false,
  canRedo: false,
  undoLabel: null,
  redoLabel: null,
  hydrated: false,
  workspaceEpoch: 0,
  loading: false,
  error: null,

  viewMode: initialPrefs.viewMode,
  groupBy: initialPrefs.groupBy,
  selectedNodeIds: new Set<string>(),
  columnsPath: [],
  searchQuery: '',
  statusFilter: 'all',
  sortBy: 'recent',

  navHistory: [],
  navIndex: -1,

  trimBanner: null,
  importWarnings: null,

  applyServerTree: (payload) => set(s => {
    const validIds = new Set(payload.node_order ?? Object.keys(payload.nodes ?? {}));
    const prunedSelection = new Set([...s.selectedNodeIds].filter(id => validIds.has(id)));
    return {
      nodes: payload.nodes ?? {},
      nodeOrder: payload.node_order ?? Object.keys(payload.nodes ?? {}),
      folders: payload.folders ?? [],
      windowNames: payload.window_names ?? {},
      totalCacheBytes: payload.total_cache_bytes ?? 0,
      canUndo: Boolean(payload.can_undo),
      canRedo: Boolean(payload.can_redo),
      undoLabel: payload.undo_label ?? null,
      redoLabel: payload.redo_label ?? null,
      hydrated: true,
      selectedNodeIds: prunedSelection,
    };
  }),

  resetTree: () => set(s => ({
    nodes: {},
    nodeOrder: [],
    folders: [],
    windowNames: {},
    totalCacheBytes: 0,
    canUndo: false,
    canRedo: false,
    undoLabel: null,
    redoLabel: null,
    hydrated: false,
    workspaceEpoch: s.workspaceEpoch + 1,
    error: null,
    selectedNodeIds: new Set<string>(),
    columnsPath: [],
    navHistory: [],
    navIndex: -1,
    trimBanner: null,
    importWarnings: null,
  })),

  setViewMode: (viewMode) => {
    if (!isPopoutTreeViewMode(viewMode)) return;
    saveTreePrefs(viewMode, get().groupBy);
    set({ viewMode });
  },

  setGroupBy: (groupBy) => {
    if (!isPopoutTreeGroupBy(groupBy)) return;
    saveTreePrefs(get().viewMode, groupBy);
    set({ groupBy, columnsPath: [] });
  },

  toggleSelectNodes: (nodeIds) => set(s => {
    const next = new Set(s.selectedNodeIds);
    const allSelected = nodeIds.length > 0 && nodeIds.every(id => next.has(id));
    for (const id of nodeIds) {
      if (allSelected) next.delete(id);
      else next.add(id);
    }
    return { selectedNodeIds: next };
  }),

  setSelectedNodeIds: (nodeIds) => set({ selectedNodeIds: new Set(nodeIds) }),

  clearSelection: () => set({ selectedNodeIds: new Set<string>() }),

  setColumnsPath: (columnsPath) => set({ columnsPath }),
  setSearchQuery: (searchQuery) => set({ searchQuery }),
  setStatusFilter: (statusFilter) => set({ statusFilter }),
  setSortBy: (sortBy) => set({ sortBy }),
  setError: (error) => set({ error }),
  setTrimBanner: (trimBanner) => set({ trimBanner }),
  setImportWarnings: (importWarnings) => set({ importWarnings }),

  recordNavigation: (prevActiveIds, prevLabel, nextActiveIds, nextLabel) => set(s => {
    const prevSorted = [...new Set(prevActiveIds)].sort();
    const nextSorted = [...new Set(nextActiveIds)].sort();
    if (nextSorted.length === 0) return {};

    let history = s.navHistory.slice(0, s.navIndex + 1);
    const now = Date.now();
    if (history.length === 0 && prevSorted.length > 0 && !sameIds(prevSorted, nextSorted)) {
      history.push({ activeDatasetIds: prevSorted, label: prevLabel, timestamp: now - 1 });
    }
    const last = history[history.length - 1];
    if (last && sameIds(last.activeDatasetIds, nextSorted)) {
      return { navHistory: history, navIndex: history.length - 1 };
    }
    history = [...history, { activeDatasetIds: nextSorted, label: nextLabel, timestamp: now }];
    if (history.length > 50) history = history.slice(history.length - 50);
    return { navHistory: history, navIndex: history.length - 1 };
  }),

  pruneNavHistory: (validIds) => set(s => {
    if (!s.navHistory.length) return {};
    const kept: TreeNavEntry[] = [];
    let newIndex = -1;
    s.navHistory.forEach((entry, idx) => {
      const surviving = entry.activeDatasetIds.filter(id => validIds.has(id));
      if (!surviving.length) return;
      const last = kept[kept.length - 1];
      if (!last || !sameIds(last.activeDatasetIds, surviving)) {
        kept.push({ ...entry, activeDatasetIds: surviving });
      }
      if (idx <= s.navIndex) newIndex = kept.length - 1;
    });
    if (kept.length > 0 && newIndex < 0) newIndex = 0;
    return { navHistory: kept, navIndex: Math.min(newIndex, kept.length - 1) };
  }),

  setNavIndex: (navIndex) => set({ navIndex }),

  resetNav: () => set({ navHistory: [], navIndex: -1 }),
}));
