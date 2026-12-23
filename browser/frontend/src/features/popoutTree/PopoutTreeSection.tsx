import { useEffect, useMemo, useRef, useState, type ChangeEvent } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { trimPopoutTreeApi } from '../../api/popoutTree';
import { ArrowLeft, ArrowRight, Download, FolderOpen, RedoIcon, Trash, UndoIcon, X } from '../../components/ui/Icons';
import { useBrowserStore } from '../../stores/browserStore';
import { ColumnsMillerView } from './ColumnsMillerView';
import { FoldersOutlineView } from './FoldersOutlineView';
import { ListSearchView } from './ListSearchView';
import type { NodeUiCallbacks } from './NodeActionMenu';
import {
  activateTreeNode,
  createTreeFolderAction,
  deleteTreeFolderAction,
  goBackInTree,
  goForwardInTree,
  jumpToPopoutWindow,
  moveTreeNodesToFolderAction,
  openPopoutTreeFileAction,
  redoTreeTrimAction,
  refreshPopoutTree,
  renameTreeFolderAction,
  renameTreeNodeAction,
  renameWindowGroupAction,
  savePopoutTreeFileAction,
  trimTreeNodesAction,
  undoTreeTrimAction,
  updateTreeNodeNoteAction,
} from './popoutTreeActions';
import {
  buildTreeGroups,
  computeTrimPreview,
  filterAndSortListUnits,
  formatBytes,
  nodeDisplayName,
  resolveNodeLiveStatus,
} from './popoutTreeModel';
import { railTileColor } from '../../utils/railTileColor';
import { usePopoutTreeStore } from './popoutTreeStore';
import { TreeGraphView } from './TreeGraphView';
import type { PopoutTreeGroupBy, PopoutTreeViewMode, TwinUnit } from './types';

const VIEW_TABS: Array<{ id: PopoutTreeViewMode; label: string }> = [
  { id: 'tree', label: 'Tree' },
  { id: 'folders', label: 'Folders' },
  { id: 'columns', label: 'Columns' },
  { id: 'list', label: 'List' },
];

export function PopoutTreeSection() {
  const { datasets, panels, publicMode, collapsedRows, fullViewPanelId } = useBrowserStore(useShallow(s => ({
    datasets: s.datasets,
    panels: s.panels,
    publicMode: s.publicMode,
    collapsedRows: s.collapsedRows,
    fullViewPanelId: s.fullViewPanelId,
  })));
  const vis = useMemo(() => ({ collapsedRows, fullViewPanelId }), [collapsedRows, fullViewPanelId]);

  const {
    nodes,
    nodeOrder,
    folders,
    windowNames,
    totalCacheBytes,
    canUndo,
    canRedo,
    undoLabel,
    redoLabel,
    viewMode,
    groupBy,
    selectedNodeIds,
    columnsPath,
    searchQuery,
    statusFilter,
    sortBy,
    navHistory,
    navIndex,
    trimBanner,
    importWarnings,
    error,
    setViewMode,
    setGroupBy,
    toggleSelectNodes,
    clearSelection,
    setColumnsPath,
    setSearchQuery,
    setStatusFilter,
    setSortBy,
    setError,
    setTrimBanner,
    setImportWarnings,
  } = usePopoutTreeStore(useShallow(s => ({
    nodes: s.nodes,
    nodeOrder: s.nodeOrder,
    folders: s.folders,
    windowNames: s.windowNames,
    totalCacheBytes: s.totalCacheBytes,
    canUndo: s.canUndo,
    canRedo: s.canRedo,
    undoLabel: s.undoLabel,
    redoLabel: s.redoLabel,
    viewMode: s.viewMode,
    groupBy: s.groupBy,
    selectedNodeIds: s.selectedNodeIds,
    columnsPath: s.columnsPath,
    searchQuery: s.searchQuery,
    statusFilter: s.statusFilter,
    sortBy: s.sortBy,
    navHistory: s.navHistory,
    navIndex: s.navIndex,
    trimBanner: s.trimBanner,
    importWarnings: s.importWarnings,
    error: s.error,
    setViewMode: s.setViewMode,
    setGroupBy: s.setGroupBy,
    toggleSelectNodes: s.toggleSelectNodes,
    clearSelection: s.clearSelection,
    setColumnsPath: s.setColumnsPath,
    setSearchQuery: s.setSearchQuery,
    setStatusFilter: s.setStatusFilter,
    setSortBy: s.setSortBy,
    setError: s.setError,
    setTrimBanner: s.setTrimBanner,
    setImportWarnings: s.setImportWarnings,
  })));

  const fileInputRef = useRef<HTMLInputElement>(null);

  const [pendingTrim, setPendingTrim] = useState<{ nodeIds: string[]; mode: 'this' | 'branch' } | null>(null);
  const [serverDryRun, setServerDryRun] = useState<{ datasets: number; reads: number; cacheBytes: number; reparentedNodeIds: string[] } | null>(null);
  const [renamingUnit, setRenamingUnit] = useState<{ items: Array<{ nodeId: string; fallback: string; draft: string }> } | null>(null);
  const [notingUnit, setNotingUnit] = useState<{ nodeId: string; title: string; draft: string } | null>(null);
  const [renamingWindow, setRenamingWindow] = useState<{ windowKey: string; draft: string } | null>(null);

  const datasetsKey = datasets.map(d => d.id).join(',');
  useEffect(() => {
    if (!publicMode) void refreshPopoutTree({ quiet: true });
  }, [publicMode, datasetsKey]);

  // Fetch exact server dry-run preview when confirming a trim so shared-artifact cache savings are exact across forks (L1).
  useEffect(() => {
    if (!pendingTrim) {
      setServerDryRun(null);
      return;
    }
    let cancelled = false;
    setServerDryRun(null);
    void trimPopoutTreeApi(pendingTrim.nodeIds, pendingTrim.mode, true)
      .then(res => {
        if (cancelled || !res?.success || !res.freed) return;
        setServerDryRun({
          datasets: res.freed.datasets,
          reads: res.freed.reads,
          cacheBytes: res.freed.cache_bytes,
          reparentedNodeIds: res.reparented_node_ids ?? [],
        });
      })
      .catch(() => { /* fall back cleanly to local preview */ });
    return () => { cancelled = true; };
  }, [pendingTrim]);

  const popoutCount = useMemo(
    () => nodeOrder.filter(id => nodes[id]?.kind === 'popout').length,
    [nodes, nodeOrder],
  );
  const hasExportableTree = popoutCount > 0 || folders.length > 0 || Object.keys(windowNames).length > 0;

  const sourceNodes = useMemo(
    () => nodeOrder
      .map(id => nodes[id])
      .filter((n): n is NonNullable<typeof n> => Boolean(n && n.kind === 'source')),
    [nodes, nodeOrder],
  );

  const groups = useMemo(
    () => buildTreeGroups(nodes, nodeOrder, folders, windowNames, datasets, panels, groupBy, vis),
    [nodes, nodeOrder, folders, windowNames, datasets, panels, groupBy, vis],
  );

  const listUnits = useMemo(
    () => filterAndSortListUnits(nodes, nodeOrder, folders, windowNames, datasets, panels, {
      query: searchQuery,
      statusFilter,
      sortBy,
      vis,
    }),
    [nodes, nodeOrder, folders, windowNames, datasets, panels, searchQuery, statusFilter, sortBy, vis],
  );

  const selectedTrimPreview = useMemo(() => {
    if (selectedNodeIds.size === 0) return null;
    return computeTrimPreview(nodes, nodeOrder, [...selectedNodeIds], 'this');
  }, [nodes, nodeOrder, selectedNodeIds]);

  const pendingTrimPreview = useMemo(() => {
    if (!pendingTrim) return null;
    const local = computeTrimPreview(nodes, nodeOrder, pendingTrim.nodeIds, pendingTrim.mode);
    return serverDryRun ? { ...local, ...serverDryRun } : local;
  }, [nodes, nodeOrder, pendingTrim, serverDryRun]);

  if (publicMode) {
    return (
      <div className="text-[11px] text-gray-500 dark:text-gray-400">
        Pop-out lineage management is available in local workspaces.
      </div>
    );
  }

  const callbacks: NodeUiCallbacks = {
    onActivate: (nodeId, addAlongside) => { void activateTreeNode(nodeId, { addAlongside }); },
    onJumpWindow: (unit: TwinUnit) => jumpToPopoutWindow(unit.window),
    onStartRename: (unit: TwinUnit) => {
      if (!unit.nodes.length) return;
      setRenamingUnit({
        items: unit.nodes.map(n => ({
          nodeId: n.id,
          fallback: n.label,
          draft: nodeDisplayName(n),
        })),
      });
    },
    onStartNote: (unit: TwinUnit) => {
      const target = unit.nodes[0];
      if (!target) return;
      setNotingUnit({ nodeId: target.id, title: unit.displayTitle, draft: target.note || '' });
    },
    onMoveToFolder: (nodeIds, folderId) => { void moveTreeNodesToFolderAction(nodeIds, folderId); },
    onSaveBranch: (nodeId) => { void savePopoutTreeFileAction(nodeId); },
    onRequestTrim: (nodeIds, mode) => setPendingTrim({ nodeIds, mode }),
    onToggleSelect: (nodeIds) => toggleSelectNodes(nodeIds),
    selectedNodeIds,
    folders,
  };

  const handleFileChange = async (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    try {
      const text = await file.text();
      const parsed = JSON.parse(text) as Record<string, unknown>;
      await openPopoutTreeFileAction(parsed, { merge: true, openActive: false });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to parse tree file');
    }
  };

  const canGoBack = navIndex > 0;
  const canGoForward = navIndex >= 0 && navIndex < navHistory.length - 1;

  return (
    <div className="space-y-2" data-testid="popout-tree-section">
      {/* Navigation, Undo/Redo, and Save/Open tree toolbar */}
      <div className="flex flex-wrap items-center gap-1">
        <div className="inline-flex items-center rounded border border-gray-200 bg-white dark:border-white/10 dark:bg-white/5">
          <button
            type="button"
            disabled={!canGoBack}
            onClick={() => void goBackInTree()}
            data-testid="popout-tree-back"
            title={canGoBack ? `Back to ${navHistory[navIndex - 1]?.label ?? 'previous'}` : 'Back'}
            aria-label="Back in pop-out history"
            className="px-1.5 py-1 text-gray-700 hover:bg-gray-100 disabled:opacity-35 dark:text-gray-200 dark:hover:bg-white/10"
          >
            <ArrowLeft size={12} />
          </button>
          <button
            type="button"
            disabled={!canGoForward}
            onClick={() => void goForwardInTree()}
            data-testid="popout-tree-forward"
            title={canGoForward ? `Forward to ${navHistory[navIndex + 1]?.label ?? 'next'}` : 'Forward'}
            aria-label="Forward in pop-out history"
            className="border-l border-gray-200 px-1.5 py-1 text-gray-700 hover:bg-gray-100 disabled:opacity-35 dark:border-white/10 dark:text-gray-200 dark:hover:bg-white/10"
          >
            <ArrowRight size={12} />
          </button>
        </div>

        {(canUndo || canRedo) && (
          <div className="inline-flex items-center rounded border border-gray-200 bg-white dark:border-white/10 dark:bg-white/5">
            <button
              type="button"
              disabled={!canUndo}
              onClick={() => void undoTreeTrimAction()}
              data-testid="popout-tree-undo"
              title={undoLabel ? `Undo: ${undoLabel}` : 'Undo trim'}
              aria-label="Undo trim"
              className="px-1.5 py-1 text-gray-700 hover:bg-gray-100 disabled:opacity-35 dark:text-gray-200 dark:hover:bg-white/10"
            >
              <UndoIcon size={12} />
            </button>
            <button
              type="button"
              disabled={!canRedo}
              onClick={() => void redoTreeTrimAction()}
              data-testid="popout-tree-redo"
              title={redoLabel ? `Redo: ${redoLabel}` : 'Redo trim'}
              aria-label="Redo trim"
              className="border-l border-gray-200 px-1.5 py-1 text-gray-700 hover:bg-gray-100 disabled:opacity-35 dark:border-white/10 dark:text-gray-200 dark:hover:bg-white/10"
            >
              <RedoIcon size={12} />
            </button>
          </div>
        )}

        <div className="ml-auto flex items-center gap-1">
          <button
            type="button"
            disabled={!hasExportableTree}
            onClick={() => void savePopoutTreeFileAction(null)}
            data-testid="popout-tree-save"
            title="Save whole pop-out tree as portable JSON (saved read-ID lists + provenance, no BAMs)"
            className="inline-flex items-center gap-1 rounded border border-gray-200 bg-white px-1.5 py-0.5 text-[11px] text-gray-700 hover:bg-gray-50 disabled:opacity-40 dark:border-white/10 dark:bg-white/5 dark:text-gray-200 dark:hover:bg-white/10"
          >
            <Download size={11} /> Save tree…
          </button>
          <button
            type="button"
            onClick={() => fileInputRef.current?.click()}
            data-testid="popout-tree-open"
            title="Open a saved pop-out tree JSON and check source BAMs for missing read IDs"
            className="inline-flex items-center gap-1 rounded border border-gray-200 bg-white px-1.5 py-0.5 text-[11px] text-gray-700 hover:bg-gray-50 dark:border-white/10 dark:bg-white/5 dark:text-gray-200 dark:hover:bg-white/10"
          >
            <FolderOpen size={11} /> Open tree…
          </button>
          <input
            ref={fileInputRef}
            type="file"
            accept=".json,application/json"
            onChange={handleFileChange}
            className="hidden"
            data-testid="popout-tree-file-input"
          />
        </div>
      </div>

      {/* View switcher (remembered) + Grouping selector */}
      <div className="flex flex-wrap items-center gap-1.5">
        <div
          role="tablist"
          aria-label="Pop-out tree view"
          className="inline-flex rounded border border-gray-200 bg-gray-100/80 p-0.5 dark:border-white/10 dark:bg-white/5"
        >
          {VIEW_TABS.map(tab => (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={viewMode === tab.id}
              onClick={() => setViewMode(tab.id)}
              data-testid={`popout-tree-view-${tab.id}`}
              className={`rounded px-1.5 py-0.5 text-[10.5px] font-medium transition-colors ${
                viewMode === tab.id
                  ? 'bg-white text-gray-900 shadow-sm dark:bg-dark-surface dark:text-white'
                  : 'text-gray-600 hover:text-gray-900 dark:text-gray-400 dark:hover:text-gray-200'
              }`}
            >
              {tab.label}
            </button>
          ))}
        </div>

        <label className="ml-auto flex items-center gap-1 text-[10.5px] text-gray-500 dark:text-gray-400">
          <span>Group</span>
          <select
            value={groupBy}
            onChange={e => setGroupBy(e.target.value as PopoutTreeGroupBy)}
            data-testid="popout-tree-group-select"
            aria-label="Group pop-out tree by"
            className="rounded border border-gray-200 bg-white px-1 py-0.5 text-[10.5px] text-gray-700 dark:border-white/10 dark:bg-dark-bg dark:text-gray-200"
          >
            <option value="window">By window</option>
            <option value="dataset">By dataset</option>
            <option value="folders">User folders</option>
            <option value="none">None</option>
          </select>
        </label>
      </div>

      {/* Summary line */}
      {popoutCount > 0 && (
        <div className="flex items-center justify-between text-[10.5px] text-gray-500 dark:text-gray-400">
          <span>
            {popoutCount} pop-out{popoutCount === 1 ? '' : 's'} saved
            {totalCacheBytes > 0 ? ` · ${formatBytes(totalCacheBytes)} cache` : ''}
          </span>
          <span className="opacity-75">Shift-click: add alongside</span>
        </div>
      )}

      {/* Clickable source dataset roots strip so users can always jump back to source datasets */}
      {sourceNodes.length > 0 && popoutCount > 0 && (
        <div
          className="flex flex-wrap items-center gap-1 text-[10.5px]"
          data-testid="popout-tree-sources-bar"
        >
          <span className="text-gray-400 dark:text-gray-500">Sources:</span>
          {sourceNodes.map(src => {
            const st = resolveNodeLiveStatus(src, datasets, panels, vis);
            const active = st === 'active';
            const closed = st === 'closed';
            return (
              <button
                key={src.id}
                type="button"
                onClick={e => void activateTreeNode(src.id, { addAlongside: e.shiftKey })}
                data-testid={`popout-source-pill-${src.id}`}
                data-status={st}
                title={`Switch to source ${nodeDisplayName(src)} (${st}); Shift-click to add alongside`}
                className={`inline-flex max-w-[11rem] items-center gap-1 rounded-full border px-1.5 py-0.5 text-[10.5px] transition-colors ${
                  active
                    ? 'border-brand-500/70 bg-brand-50 font-medium text-brand-800 dark:border-brand-400/60 dark:bg-brand-500/20 dark:text-brand-200'
                    : closed
                      ? 'border-dashed border-gray-300 text-gray-500 opacity-65 hover:opacity-100 dark:border-gray-600 dark:text-gray-400'
                      : 'border-gray-200 bg-white text-gray-700 hover:border-brand-400 dark:border-white/10 dark:bg-white/5 dark:text-gray-200'
                }`}
              >
                <span
                  className="h-2 w-2 flex-shrink-0 rounded-full"
                  style={{ backgroundColor: railTileColor(src.color) }}
                  aria-hidden="true"
                />
                <span className="truncate">{nodeDisplayName(src)}</span>
              </button>
            );
          })}
        </div>
      )}

      {/* Missing read-IDs / changed source BAM warning banner */}
      {importWarnings && (importWarnings.warnings.length > 0 || importWarnings.totalMissing > 0) && (
        <div
          role="alert"
          data-testid="popout-tree-warning-banner"
          className="rounded-md border border-amber-400/60 bg-amber-50 p-2 text-[11px] text-amber-900 dark:border-amber-400/40 dark:bg-amber-500/15 dark:text-amber-100"
        >
          <div className="flex items-start justify-between gap-1 font-semibold">
            <span>
              {importWarnings.totalMissing > 0
                ? `${importWarnings.totalMissing.toLocaleString()} saved read ID${importWarnings.totalMissing === 1 ? '' : 's'} missing`
                : 'Source BAM check notice'}
            </span>
            <button type="button" onClick={() => setImportWarnings(null)} aria-label="Dismiss warning" className="opacity-70 hover:opacity-100">
              <X size={12} />
            </button>
          </div>
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-[10.5px]">
            {importWarnings.warnings.slice(0, 4).map((w, i) => (
              <li key={i}>{w}</li>
            ))}
            {importWarnings.warnings.length > 4 && (
              <li>+{importWarnings.warnings.length - 4} more warning(s)</li>
            )}
          </ul>
        </div>
      )}

      {/* Undoable Trim completion banner */}
      {trimBanner && (
        <div
          role="status"
          data-testid="popout-tree-trim-banner"
          className="flex items-center justify-between gap-2 rounded-md border border-slate-300 bg-slate-900 px-2 py-1.5 text-[11px] text-white dark:border-white/20 dark:bg-slate-100 dark:text-slate-900"
        >
          <span className="min-w-0 flex-1">{trimBanner.message}</span>
          {trimBanner.canUndo && (
            <button
              type="button"
              onClick={() => void undoTreeTrimAction()}
              data-testid="popout-trim-banner-undo"
              className="flex-shrink-0 rounded px-1.5 py-0.5 font-semibold text-sky-300 hover:bg-white/10 dark:text-sky-700"
            >
              Undo
            </button>
          )}
          <button type="button" onClick={() => setTrimBanner(null)} aria-label="Dismiss trim notice" className="opacity-70 hover:opacity-100">
            <X size={12} />
          </button>
        </div>
      )}

      {/* Error banner */}
      {error && (
        <div
          role="alert"
          data-testid="popout-tree-error"
          className="flex items-start justify-between gap-1 rounded-md border border-red-300 bg-red-50 px-2 py-1 text-[11px] text-red-700 dark:border-red-500/40 dark:bg-red-500/15 dark:text-red-200"
        >
          <span>{error}</span>
          <button type="button" onClick={() => setError(null)} aria-label="Dismiss error">
            <X size={12} />
          </button>
        </div>
      )}

      {/* Multi-select trim bar */}
      {selectedTrimPreview && selectedTrimPreview.datasets > 0 && (
        <div
          data-testid="popout-tree-multiselect-bar"
          className="flex flex-wrap items-center gap-1 rounded-md border border-red-200 bg-red-50/70 px-2 py-1 text-[10.5px] dark:border-red-500/30 dark:bg-red-500/10"
        >
          <span className="font-medium text-red-800 dark:text-red-200">
            {selectedTrimPreview.datasets} selected · {selectedTrimPreview.reads.toLocaleString()} reads · {formatBytes(selectedTrimPreview.cacheBytes)}
          </span>
          <div className="ml-auto flex items-center gap-1">
            <button
              type="button"
              onClick={() => setPendingTrim({ nodeIds: [...selectedNodeIds], mode: 'this' })}
              data-testid="popout-multiselect-trim-this"
              className="rounded bg-red-600 px-1.5 py-0.5 font-medium text-white hover:bg-red-700"
            >
              Trim selected
            </button>
            <button
              type="button"
              onClick={() => setPendingTrim({ nodeIds: [...selectedNodeIds], mode: 'branch' })}
              data-testid="popout-multiselect-trim-branch"
              className="rounded border border-red-400 px-1.5 py-0.5 text-red-700 hover:bg-red-100 dark:text-red-300 dark:hover:bg-red-500/20"
            >
              Trim branches
            </button>
            <button
              type="button"
              onClick={clearSelection}
              className="rounded px-1 py-0.5 text-gray-500 hover:text-gray-800 dark:text-gray-300"
            >
              Clear
            </button>
          </div>
        </div>
      )}

      {/* Trim confirmation card showing exact datasets + reads + cache disk freed */}
      {pendingTrim && pendingTrimPreview && (
        <div
          data-testid="popout-trim-confirm"
          className="rounded-md border border-red-300 bg-red-50 p-2 text-[11px] dark:border-red-500/40 dark:bg-red-950/40"
        >
          <div className="flex items-center gap-1 font-semibold text-red-800 dark:text-red-200">
            <Trash size={12} />
            <span>{pendingTrim.mode === 'branch' ? 'Trim branch' : 'Trim selected'}</span>
          </div>
          <div className="mt-1 text-red-900/90 dark:text-red-100/90" data-testid="popout-trim-stats">
            Frees <strong>{pendingTrimPreview.datasets} dataset{pendingTrimPreview.datasets === 1 ? '' : 's'}</strong> ·{' '}
            <strong>{pendingTrimPreview.reads.toLocaleString()} reads</strong> ·{' '}
            <strong>{formatBytes(pendingTrimPreview.cacheBytes)}</strong> cache disk.
          </div>
          {pendingTrim.mode === 'this' && pendingTrimPreview.reparentedNodeIds.length > 0 && (
            <div className="mt-0.5 text-[10.5px] text-red-800/80 dark:text-red-200/80" data-testid="popout-trim-reparent-note">
              {pendingTrimPreview.reparentedNodeIds.length} child pop-out{pendingTrimPreview.reparentedNodeIds.length === 1 ? '' : 's'} will be re-parented up.
            </div>
          )}
          <div className="mt-1.5 flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => {
                const { nodeIds, mode } = pendingTrim;
                setPendingTrim(null);
                void trimTreeNodesAction(nodeIds, mode);
              }}
              data-testid="popout-trim-confirm-button"
              className="rounded bg-red-600 px-2 py-0.5 font-medium text-white hover:bg-red-700"
            >
              Trim (undoable)
            </button>
            <button
              type="button"
              onClick={() => setPendingTrim(null)}
              data-testid="popout-trim-cancel-button"
              className="rounded border border-gray-300 bg-white px-2 py-0.5 text-gray-700 hover:bg-gray-50 dark:border-gray-600 dark:bg-dark-surface dark:text-gray-200"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Inline Rename node dialog (supports single node or linked twin pair) */}
      {renamingUnit && (
        <div
          data-testid="popout-rename-dialog"
          className="rounded-md border border-brand-300 bg-brand-50/50 p-2 text-[11px] dark:border-brand-500/40 dark:bg-brand-500/10"
        >
          <div className="mb-1 font-medium text-gray-800 dark:text-gray-100">
            {renamingUnit.items.length > 1 ? 'Rename linked twins' : 'Rename pop-out'}
          </div>
          <div className="space-y-1">
            {renamingUnit.items.map((item, idx) => (
              <input
                key={item.nodeId}
                type="text"
                value={item.draft}
                autoFocus={idx === 0}
                placeholder={item.fallback}
                data-testid={idx === 0 ? 'popout-node-rename-input' : `popout-node-rename-input-${idx}`}
                onChange={e => {
                  const val = e.target.value;
                  setRenamingUnit(prev => prev ? {
                    items: prev.items.map((x, i) => (i === idx ? { ...x, draft: val } : x)),
                  } : null);
                }}
                onKeyDown={e => {
                  if (e.key === 'Enter') {
                    const items = renamingUnit.items;
                    setRenamingUnit(null);
                    void (async () => {
                      for (const x of items) await renameTreeNodeAction(x.nodeId, x.draft.trim() || null);
                    })();
                  } else if (e.key === 'Escape') {
                    setRenamingUnit(null);
                  }
                }}
                className="w-full rounded border border-gray-300 bg-white px-1.5 py-0.5 text-[11px] dark:border-gray-600 dark:bg-dark-bg dark:text-gray-100"
              />
            ))}
          </div>
          <div className="mt-1.5 flex items-center gap-1">
            <button
              type="button"
              data-testid="popout-node-rename-save"
              onClick={() => {
                const items = renamingUnit.items;
                setRenamingUnit(null);
                void (async () => {
                  for (const x of items) await renameTreeNodeAction(x.nodeId, x.draft.trim() || null);
                })();
              }}
              className="rounded bg-brand-600 px-2 py-0.5 font-medium text-white hover:bg-brand-700"
            >
              Save
            </button>
            <button
              type="button"
              onClick={() => setRenamingUnit(null)}
              className="rounded px-1.5 py-0.5 text-gray-500 hover:text-gray-800 dark:text-gray-300"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Inline Note editor */}
      {notingUnit && (
        <div
          data-testid="popout-note-dialog"
          className="rounded-md border border-brand-300 bg-brand-50/50 p-2 text-[11px] dark:border-brand-500/40 dark:bg-brand-500/10"
        >
          <div className="mb-1 truncate font-medium text-gray-800 dark:text-gray-100">
            Note for {notingUnit.title}
          </div>
          <textarea
            rows={2}
            value={notingUnit.draft}
            autoFocus
            data-testid="popout-node-note-input"
            onChange={e => setNotingUnit({ ...notingUnit, draft: e.target.value })}
            placeholder="Record hypothesis, motif, or cluster observations…"
            className="w-full rounded border border-gray-300 bg-white px-1.5 py-1 text-[11px] dark:border-gray-600 dark:bg-dark-bg dark:text-gray-100"
          />
          <div className="mt-1 flex items-center gap-1">
            <button
              type="button"
              data-testid="popout-node-note-save"
              onClick={() => {
                void updateTreeNodeNoteAction(notingUnit.nodeId, notingUnit.draft);
                setNotingUnit(null);
              }}
              className="rounded bg-brand-600 px-2 py-0.5 font-medium text-white hover:bg-brand-700"
            >
              Save note
            </button>
            <button
              type="button"
              onClick={() => setNotingUnit(null)}
              className="rounded px-1.5 py-0.5 text-gray-500 hover:text-gray-800 dark:text-gray-300"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Inline Window Group Rename dialog */}
      {renamingWindow && (
        <div
          data-testid="popout-window-rename-dialog"
          className="rounded-md border border-brand-300 bg-brand-50/50 p-2 text-[11px] dark:border-brand-500/40 dark:bg-brand-500/10"
        >
          <div className="mb-1 font-medium text-gray-800 dark:text-gray-100">Window label</div>
          <div className="flex items-center gap-1">
            <input
              type="text"
              value={renamingWindow.draft}
              autoFocus
              placeholder="Custom locus name (empty = nearest gene)"
              data-testid="popout-window-rename-input"
              onChange={e => setRenamingWindow({ ...renamingWindow, draft: e.target.value })}
              onKeyDown={e => {
                if (e.key === 'Enter') {
                  void renameWindowGroupAction(renamingWindow.windowKey, renamingWindow.draft.trim() || null);
                  setRenamingWindow(null);
                } else if (e.key === 'Escape') {
                  setRenamingWindow(null);
                }
              }}
              className="min-w-0 flex-1 rounded border border-gray-300 bg-white px-1.5 py-0.5 text-[11px] dark:border-gray-600 dark:bg-dark-bg dark:text-gray-100"
            />
            <button
              type="button"
              data-testid="popout-window-rename-save"
              onClick={() => {
                void renameWindowGroupAction(renamingWindow.windowKey, renamingWindow.draft.trim() || null);
                setRenamingWindow(null);
              }}
              className="rounded bg-brand-600 px-2 py-0.5 font-medium text-white hover:bg-brand-700"
            >
              Save
            </button>
            <button
              type="button"
              onClick={() => setRenamingWindow(null)}
              className="rounded px-1.5 py-0.5 text-gray-500 hover:text-gray-800 dark:text-gray-300"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Empty state or active view */}
      {popoutCount === 0 && folders.length === 0 ? (
        <div
          data-testid="popout-tree-empty"
          className="rounded-md border border-dashed border-gray-200 px-3 py-3 text-center text-[11px] text-gray-500 dark:border-white/10 dark:text-gray-400"
        >
          No cluster pop-outs yet. Pop out a cluster to start a lineage tree, or open a saved tree.
        </div>
      ) : viewMode === 'tree' ? (
        <TreeGraphView
          groups={groups}
          callbacks={callbacks}
          onStartRenameWindow={(windowKey, currentLabel) => {
            setRenamingWindow({ windowKey, draft: windowNames[windowKey] ?? currentLabel.split(' · ')[0] ?? '' });
          }}
        />
      ) : viewMode === 'folders' ? (
        <FoldersOutlineView
          groups={groups}
          folders={folders}
          callbacks={callbacks}
          onCreateFolder={name => { void createTreeFolderAction(name); }}
          onRenameFolder={(id, name) => { void renameTreeFolderAction(id, name); }}
          onDeleteFolder={id => { void deleteTreeFolderAction(id); }}
        />
      ) : viewMode === 'columns' ? (
        <ColumnsMillerView
          groups={groups}
          columnsPath={columnsPath}
          onSetColumnsPath={setColumnsPath}
          callbacks={callbacks}
        />
      ) : (
        <ListSearchView
          units={listUnits}
          searchQuery={searchQuery}
          onSearchChange={setSearchQuery}
          statusFilter={statusFilter}
          onStatusFilterChange={setStatusFilter}
          sortBy={sortBy}
          onSortByChange={setSortBy}
          callbacks={callbacks}
        />
      )}
    </div>
  );
}
