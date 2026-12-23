/**
 * Orchestrates Pop-out Tree interactions:
 * - Refresh / hydrate from server (guarded by workspaceEpoch + monotonic write sequence; M10)
 * - Click node -> bring dataset (+ linked twin) into view, unfold collapsed rows / clear conflicting
 *   full-view, and minimize others with the exact minimized-bar animation (M11, M12)
 * - Shift-click node -> add alongside currently visible panels
 * - Back / Forward navigation across viewed dataset sets (pruned on trim; never minimizes everything)
 * - Explicit Trim ('this' re-parents children / 'branch' trims subtree) + Undo / Redo
 * - Renames, notes, user folders, window names, standalone Save tree… / Open tree…
 */
import {
  createPopoutFolderApi,
  deletePopoutFolderApi,
  exportPopoutTreeApi,
  getPopoutTreeApi,
  importPopoutTreeApi,
  openPopoutTreeNodesApi,
  patchPopoutTreeNodeApi,
  redoPopoutTreeApi,
  setPopoutWindowNameApi,
  trimPopoutTreeApi,
  undoPopoutTreeApi,
  updatePopoutFolderApi,
} from '../../api/popoutTree';
import { useBrowserStore } from '../../stores/browserStore';
import { seedHistoryBaseline } from '../../stores/historySlice';
import { generatePanelId } from '../../stores/utils';
import type { Dataset, PanelConfig, ReadPoolOrigin } from '../../types';
import { formatBytes, nodeDisplayName } from './popoutTreeModel';
import { usePopoutTreeStore } from './popoutTreeStore';

const errorText = (err: unknown) => (err instanceof Error ? err.message : String(err));

let inflightRefresh: Promise<void> | null = null;
let refreshNeedsTrailing = false;
let treeMutationSeq = 0;
let activeNavSeq = 0;

function applyTreeIfFresh(
  payload: Parameters<ReturnType<typeof usePopoutTreeStore.getState>['applyServerTree']>[0],
  epoch: number,
  expectedMutationSeq?: number,
): boolean {
  const store = usePopoutTreeStore.getState();
  if (store.workspaceEpoch !== epoch) return false;
  if (expectedMutationSeq !== undefined && expectedMutationSeq !== treeMutationSeq) return false;
  store.applyServerTree(payload);
  return true;
}

function pruneNavAgainstCurrentState(): void {
  const validIds = new Set<string>([
    ...usePopoutTreeStore.getState().nodeOrder,
    ...useBrowserStore.getState().datasets.map(d => d.id),
  ]);
  usePopoutTreeStore.getState().pruneNavHistory(validIds);
}

export async function refreshPopoutTree(opts: { quiet?: boolean } = {}): Promise<void> {
  if (inflightRefresh && opts.quiet) {
    refreshNeedsTrailing = true;
    return inflightRefresh;
  }
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  const seqAtStart = treeMutationSeq;
  const run = (async () => {
    try {
      const payload = await getPopoutTreeApi({ quiet: opts.quiet ?? true });
      if (payload?.success) {
        applyTreeIfFresh(payload, epoch, seqAtStart);
      }
    } catch {
      // Quiet background sync should not disrupt browsing if server is resetting or in public mode.
    }
  })();
  if (opts.quiet) {
    inflightRefresh = run.finally(() => {
      inflightRefresh = null;
      if (refreshNeedsTrailing) {
        refreshNeedsTrailing = false;
        void refreshPopoutTree({ quiet: true });
      }
    });
    return inflightRefresh;
  }
  return run;
}

/** Open the Data sidebar and expand/scroll to the "Pop-out tree" subsection. */
export function openPopoutTreeSidebar(): void {
  window.dispatchEvent(new CustomEvent('fiberbrowser:open-sidebar-section', {
    detail: { sectionId: 'file', subsectionId: 'file.popout_tree' },
  }));
  void refreshPopoutTree({ quiet: true });
}

function makePanelForRestoredDataset(ds: Dataset, existingPanels: readonly PanelConfig[]): PanelConfig {
  const srcId = ds.read_pool?.source_dataset_id ?? undefined;
  const template = existingPanels.find(p => p.contentType === 'dataset' && p.datasetId === srcId)
    ?? existingPanels.find(p => p.contentType === 'dataset');
  const subTracks = template?.subTracks?.length
    ? template.subTracks.map(t => ({ ...t }))
    : [{ type: 'reads' as const, visible: true }];
  return {
    id: generatePanelId(),
    contentType: 'dataset',
    datasetId: ds.id,
    stateKey: ds.id,
    subTracks,
    collapsed: false,
    linkGroup: null,
    layoutRow: template?.layoutRow ?? 0,
    ...(srcId ? { popOutOf: srcId } : {}),
  } as PanelConfig;
}

export function activeDatasetIdsInBrowser(): { ids: string[]; label: string } {
  const s = useBrowserStore.getState();
  const visible = s.panels.filter(
    p => p.contentType === 'dataset'
      && p.datasetId
      && !p.collapsed
      && !s.collapsedRows?.has(p.layoutRow ?? 0)
      && (!s.fullViewPanelId || s.fullViewPanelId === p.id),
  );
  const ids = [...new Set(visible.map(p => p.datasetId!))];
  const names = ids.map(id => s.datasets.find(d => d.id === id)?.label ?? id);
  return { ids, label: names.join(' + ') || 'View' };
}

/** Resolve target node + linked twin(s) (if any) in deterministic tree order. */
export function resolveTargetNodeIds(nodeId: string, includeTwin = true): string[] {
  const tree = usePopoutTreeStore.getState();
  const node = tree.nodes[nodeId];
  if (!node) return [nodeId];
  if (!includeTwin || !node.twin_group_id) return [node.id];
  const twins = tree.nodeOrder
    .filter(id => tree.nodes[id]?.twin_group_id === node.twin_group_id)
    .filter(Boolean);
  return twins.length > 0 ? twins : [node.id];
}

/**
 * Core focus routine: ensures `targetIds` are open (lazily restoring closed ones via backend),
 * checks that at least one target is resolvable BEFORE minimizing anything (M11), unfolds
 * collapsed layout rows and exits conflicting full-view mode (M12), and minimizes/restores panels
 * through `setPanelCollapsed` so the exact minimized-bar animation & notice play!
 */
async function focusDatasetSet(
  targetIds: string[],
  opts: { addAlongside?: boolean; recordNav?: boolean; historyLabel?: string } = {},
): Promise<boolean> {
  const uniqueTargets = [...new Set(targetIds.filter(Boolean))];
  if (!uniqueTargets.length) return false;

  const navSeq = ++activeNavSeq;
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  const treeStore = usePopoutTreeStore.getState();
  treeStore.setError(null);
  const beforeActive = activeDatasetIdsInBrowser();

  // Lazily reopen any target node that is currently closed on the server / store.
  const openSet = new Set(useBrowserStore.getState().datasets.map(d => d.id));
  const toOpen = uniqueTargets.filter(id => !openSet.has(id) && Boolean(treeStore.nodes[id]));
  let newlyOpened: Dataset[] = [];
  if (toOpen.length > 0) {
    treeMutationSeq += 1;
    const res = await openPopoutTreeNodesApi(toOpen, {
      allowMissing: true,
      partialOk: toOpen.length > 1,
    });
    // Discard stale response if session was reset while reopening (M10).
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return false;
    if (res.tree) usePopoutTreeStore.getState().applyServerTree(res.tree);
    const liveOpenSet = new Set(useBrowserStore.getState().datasets.map(d => d.id));
    newlyOpened = (res.datasets ?? []).filter(d => !liveOpenSet.has(d.id));
    if (res.warnings?.length || res.failed_nodes?.length) {
      const totalMissing = Object.values(res.missing_reads_by_node ?? {}).reduce((s, m) => s + (m.missing || 0), 0);
      const extraWarns = (res.failed_nodes ?? []).map(f => f.error).filter(Boolean);
      const allWarns = [...new Set([...(res.warnings ?? []), ...extraWarns])];
      if (allWarns.length > 0 || totalMissing > 0) {
        usePopoutTreeStore.getState().setImportWarnings({
          warnings: allWarns,
          totalMissing,
          missingByNode: res.missing_reads_by_node ?? {},
        });
      }
    }
    // If a newer navigation click happened while we were awaiting materialization, still register
    // newly opened datasets into browserStore if needed, but do NOT steal focus (M10)!
    if (navSeq !== activeNavSeq) {
      if (newlyOpened.length > 0) {
        useBrowserStore.setState(s => {
          const haveDs = new Set(s.datasets.map(d => d.id));
          const addedDs = newlyOpened.filter(d => !haveDs.has(d.id));
          const panels = [...s.panels];
          for (const ds of addedDs) {
            if (!panels.some(p => p.contentType === 'dataset' && p.datasetId === ds.id)) {
              panels.push({ ...makePanelForRestoredDataset(ds, panels), collapsed: true });
            }
          }
          return { datasets: [...s.datasets, ...addedDs], panels };
        });
      }
      return false;
    }
  }

  // Verify at least one target dataset actually exists before minimizing anything (M11)!
  const availableDsIds = new Set([
    ...useBrowserStore.getState().datasets.map(d => d.id),
    ...newlyOpened.map(d => d.id),
  ]);
  const resolvableTargets = uniqueTargets.filter(id => availableDsIds.has(id));
  if (resolvableTargets.length === 0) {
    return false;
  }

  const storeBefore = useBrowserStore.getState();
  seedHistoryBaseline(storeBefore, 'Before switching pop-out view', 'layout');

  if (newlyOpened.length > 0) {
    useBrowserStore.setState(s => {
      const haveDs = new Set(s.datasets.map(d => d.id));
      const addedDs = newlyOpened.filter(d => !haveDs.has(d.id));
      const panels = [...s.panels];
      for (const ds of addedDs) {
        if (!panels.some(p => p.contentType === 'dataset' && p.datasetId === ds.id)) {
          panels.push(makePanelForRestoredDataset(ds, panels));
        }
      }
      return { datasets: [...s.datasets, ...addedDs], panels };
    });
  }

  // Ensure every resolvable target dataset has at least one panel.
  useBrowserStore.setState(s => {
    const panels = [...s.panels];
    let changed = false;
    for (const id of resolvableTargets) {
      const ds = s.datasets.find(d => d.id === id);
      if (ds && !panels.some(p => p.contentType === 'dataset' && p.datasetId === id)) {
        panels.push(makePanelForRestoredDataset(ds, panels));
        changed = true;
      }
    }
    return changed ? { panels } : {};
  });

  const targetSet = new Set(resolvableTargets);
  const currentState = useBrowserStore.getState();
  const currentPanels = currentState.panels;
  const toMinimize: string[] = [];
  const toRestore: string[] = [];
  const targetPanelIds: string[] = [];
  const rowsToUnfold = new Set<number>();

  for (const p of currentPanels) {
    if (p.contentType !== 'dataset' || !p.datasetId) continue;
    if (targetSet.has(p.datasetId)) {
      targetPanelIds.push(p.id);
      const row = p.layoutRow ?? 0;
      if (currentState.collapsedRows?.has(row)) rowsToUnfold.add(row);
      if (p.collapsed) toRestore.push(p.id);
    } else if (!opts.addAlongside && !p.collapsed) {
      toMinimize.push(p.id);
    }
  }

  // Unfold any collapsed layout rows containing target panels & exit conflicting full-view mode (M12).
  const needsUnfold = rowsToUnfold.size > 0;
  const fullViewConflicts = Boolean(
    currentState.fullViewPanelId
    && (targetPanelIds.length > 1 || !targetPanelIds.includes(currentState.fullViewPanelId)),
  );
  if (needsUnfold || fullViewConflicts) {
    useBrowserStore.setState(s => {
      const nextRows = needsUnfold
        ? new Set([...(s.collapsedRows ?? [])].filter(r => !rowsToUnfold.has(r)))
        : s.collapsedRows;
      return {
        ...(needsUnfold ? { collapsedRows: nextRows } : {}),
        ...(fullViewConflicts ? { fullViewPanelId: null } : {}),
      };
    });
  }

  // Play the exact minimized-bar animation via setPanelCollapsed (history: false -> bundled into ONE snapshot below).
  for (const pid of toMinimize) {
    useBrowserStore.getState().setPanelCollapsed(pid, true, { history: false });
  }
  for (const pid of toRestore) {
    useBrowserStore.getState().setPanelCollapsed(pid, false, { history: false });
  }

  // Update targeted dataset selection for subsequent Cluster/Sort/Filter runs.
  useBrowserStore.setState(s => ({
    selectedDatasets: opts.addAlongside
      ? new Set([...s.selectedDatasets, ...targetPanelIds])
      : new Set(targetPanelIds),
  }));

  const afterActive = activeDatasetIdsInBrowser();
  if (opts.recordNav !== false && afterActive.ids.length > 0) {
    usePopoutTreeStore.getState().recordNavigation(
      beforeActive.ids,
      beforeActive.label,
      afterActive.ids,
      afterActive.label,
    );
  }

  if (newlyOpened.length > 0 || toMinimize.length > 0 || toRestore.length > 0 || needsUnfold || fullViewConflicts) {
    useBrowserStore.getState().pushSnapshot(opts.historyLabel ?? `View ${afterActive.label}`, { kind: 'layout' });
  }
  return true;
}

/**
 * Click a tree node (or breadcrumb step):
 * - Normal click: brings this dataset (+ linked twin) into view, minimizes all others (with minimized-bar animation).
 * - Shift-click (`addAlongside: true`): adds this dataset (+ linked twin) alongside currently visible panels.
 */
export async function activateTreeNode(
  nodeId: string,
  opts: { addAlongside?: boolean; includeTwin?: boolean; recordNav?: boolean } = {},
): Promise<void> {
  const targets = resolveTargetNodeIds(nodeId, opts.includeTwin ?? true);
  const tree = usePopoutTreeStore.getState();
  const label = targets.map(id => (tree.nodes[id] ? nodeDisplayName(tree.nodes[id]) : id)).join(' / ');
  try {
    await focusDatasetSet(targets, {
      addAlongside: opts.addAlongside,
      recordNav: opts.recordNav,
      historyLabel: opts.addAlongside ? `Show ${label} alongside` : `Switch to ${label}`,
    });
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function goBackInTree(): Promise<void> {
  pruneNavAgainstCurrentState();
  const s = usePopoutTreeStore.getState();
  if (s.navIndex <= 0) return;
  for (let nextIdx = s.navIndex - 1; nextIdx >= 0; nextIdx -= 1) {
    const entry = s.navHistory[nextIdx];
    if (!entry?.activeDatasetIds?.length) continue;
    try {
      const ok = await focusDatasetSet(entry.activeDatasetIds, {
        addAlongside: false,
        recordNav: false,
        historyLabel: `Back to ${entry.label}`,
      });
      if (ok) {
        usePopoutTreeStore.getState().setNavIndex(nextIdx);
        return;
      }
    } catch (err) {
      usePopoutTreeStore.getState().setError(errorText(err));
      return;
    }
  }
}

export async function goForwardInTree(): Promise<void> {
  pruneNavAgainstCurrentState();
  const s = usePopoutTreeStore.getState();
  if (s.navIndex < 0 || s.navIndex >= s.navHistory.length - 1) return;
  for (let nextIdx = s.navIndex + 1; nextIdx < s.navHistory.length; nextIdx += 1) {
    const entry = s.navHistory[nextIdx];
    if (!entry?.activeDatasetIds?.length) continue;
    try {
      const ok = await focusDatasetSet(entry.activeDatasetIds, {
        addAlongside: false,
        recordNav: false,
        historyLabel: `Forward to ${entry.label}`,
      });
      if (ok) {
        usePopoutTreeStore.getState().setNavIndex(nextIdx);
        return;
      }
    } catch (err) {
      usePopoutTreeStore.getState().setError(errorText(err));
      return;
    }
  }
}

/** Jump the main viewport to a pop-out's fitted genomic window (e.g. clicking a window badge). */
export function jumpToPopoutWindow(win: ReadPoolOrigin | null | undefined): void {
  if (!win || !win.chrom || win.end <= win.start) return;
  const s = useBrowserStore.getState();
  s.pushViewportHistory?.({ chrom: s.chrom, start: s.start, end: s.end });
  s.setViewport(win.chrom, win.start, win.end);
}

function syncPanelPopOutOfFromTree(): void {
  const nodes = usePopoutTreeStore.getState().nodes;
  useBrowserStore.setState(s => {
    let changed = false;
    const panels = s.panels.map(p => {
      if (p.contentType !== 'dataset' || !p.datasetId) return p;
      const node = nodes[p.datasetId];
      if (!node || node.kind !== 'popout') return p;
      const nextParent = node.parent_id ?? undefined;
      if (p.popOutOf === nextParent) return p;
      changed = true;
      return { ...p, popOutOf: nextParent };
    });
    return changed ? { panels } : {};
  });
}

/** Explicitly trim pop-out node(s) ('this' re-parents children; 'branch' trims descendants), undoable. */
export async function trimTreeNodesAction(
  nodeIds: string[],
  mode: 'this' | 'branch',
): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await trimPopoutTreeApi(nodeIds, mode, false);
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.closed_dataset_ids?.length) {
      const bStore = useBrowserStore.getState();
      for (const did of res.closed_dataset_ids) {
        bStore.removeDataset(did);
      }
    }
    if (res.tree) {
      usePopoutTreeStore.getState().applyServerTree(res.tree);
      syncPanelPopOutOfFromTree();
      pruneNavAgainstCurrentState();
    }
    usePopoutTreeStore.getState().clearSelection();
    const { datasets, reads, cache_bytes } = res.freed;
    const msg = `Trimmed ${datasets} dataset${datasets === 1 ? '' : 's'} · ${reads.toLocaleString()} reads · ${formatBytes(cache_bytes)} cache freed`;
    usePopoutTreeStore.getState().setTrimBanner({
      message: msg,
      datasets,
      reads,
      cacheBytes: cache_bytes,
      canUndo: Boolean(res.tree?.can_undo),
    });
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function undoTreeTrimAction(): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await undoPopoutTreeApi();
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.restored_datasets?.length) {
      useBrowserStore.setState(s => {
        const have = new Set(s.datasets.map(d => d.id));
        const added = res.restored_datasets.filter(d => !have.has(d.id));
        const panels = [...s.panels];
        for (const ds of added) {
          if (!panels.some(p => p.contentType === 'dataset' && p.datasetId === ds.id)) {
            panels.push(makePanelForRestoredDataset(ds, panels));
          }
        }
        return { datasets: [...s.datasets, ...added], panels };
      });
    }
    if (res.closed_dataset_ids?.length) {
      const bStore = useBrowserStore.getState();
      for (const did of res.closed_dataset_ids) bStore.removeDataset(did);
    }
    if (res.tree) {
      usePopoutTreeStore.getState().applyServerTree(res.tree);
      syncPanelPopOutOfFromTree();
    }
    if (res.warnings?.length || res.failed_nodes?.length) {
      const allWarns = [...new Set([...(res.warnings ?? []), ...(res.failed_nodes ?? []).map(f => f.error)])];
      usePopoutTreeStore.getState().setImportWarnings({
        warnings: allWarns,
        totalMissing: 0,
        missingByNode: {},
      });
    }
    usePopoutTreeStore.getState().setTrimBanner(null);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function redoTreeTrimAction(): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await redoPopoutTreeApi();
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.closed_dataset_ids?.length) {
      const bStore = useBrowserStore.getState();
      for (const did of res.closed_dataset_ids) bStore.removeDataset(did);
    }
    if (res.restored_datasets?.length) {
      useBrowserStore.setState(s => {
        const have = new Set(s.datasets.map(d => d.id));
        const added = res.restored_datasets.filter(d => !have.has(d.id));
        const panels = [...s.panels];
        for (const ds of added) {
          if (!panels.some(p => p.contentType === 'dataset' && p.datasetId === ds.id)) {
            panels.push(makePanelForRestoredDataset(ds, panels));
          }
        }
        return { datasets: [...s.datasets, ...added], panels };
      });
    }
    if (res.tree) {
      usePopoutTreeStore.getState().applyServerTree(res.tree);
      syncPanelPopOutOfFromTree();
      pruneNavAgainstCurrentState();
    }
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function renameTreeNodeAction(nodeId: string, customName: string | null): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await patchPopoutTreeNodeApi(nodeId, { custom_name: customName });
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.dataset) {
      useBrowserStore.setState(s => ({
        datasets: s.datasets.map(d => (d.id === res.dataset!.id ? { ...d, label: res.dataset!.label } : d)),
      }));
    }
    if (res.tree) usePopoutTreeStore.getState().applyServerTree(res.tree);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function updateTreeNodeNoteAction(nodeId: string, note: string): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await patchPopoutTreeNodeApi(nodeId, { note });
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.tree) usePopoutTreeStore.getState().applyServerTree(res.tree);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function moveTreeNodesToFolderAction(nodeIds: string[], folderId: string | null): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    let latestTree = null;
    for (const nid of nodeIds) {
      const res = await patchPopoutTreeNodeApi(nid, { folder_id: folderId });
      latestTree = res.tree;
    }
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (latestTree) usePopoutTreeStore.getState().applyServerTree(latestTree);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function createTreeFolderAction(name: string, parentId?: string | null): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await createPopoutFolderApi(name, parentId);
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.tree) usePopoutTreeStore.getState().applyServerTree(res.tree);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function renameTreeFolderAction(folderId: string, name: string): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await updatePopoutFolderApi(folderId, { name });
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.tree) usePopoutTreeStore.getState().applyServerTree(res.tree);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function deleteTreeFolderAction(folderId: string): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await deletePopoutFolderApi(folderId);
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.tree) usePopoutTreeStore.getState().applyServerTree(res.tree);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

export async function renameWindowGroupAction(windowKey: string, name: string | null): Promise<void> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await setPopoutWindowNameApi(windowKey, name);
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return;
    if (res.tree) usePopoutTreeStore.getState().applyServerTree(res.tree);
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
  }
}

/** Standalone Save tree… (whole tree or one branch): downloads portable JSON with read-ID lists (no BAMs). */
export async function savePopoutTreeFileAction(branchNodeId?: string | null): Promise<string | null> {
  usePopoutTreeStore.getState().setError(null);
  try {
    const exported = await exportPopoutTreeApi({ branchNodeId: branchNodeId ?? null, includeTwins: true });
    const iso = new Date().toISOString();
    const ts = `${iso.slice(0, 10).replace(/-/g, '')}_${iso.slice(11, 19).replace(/:/g, '')}`;
    const node = branchNodeId ? usePopoutTreeStore.getState().nodes[branchNodeId] : null;
    const slug = node
      ? nodeDisplayName(node).replace(/\s+/g, '_').replace(/[^a-zA-Z0-9_-]/g, '').slice(0, 40)
      : 'all';
    const filename = `popout_tree_${slug}_${ts}.json`;
    const blob = new Blob([JSON.stringify(exported, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
    return filename;
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
    return null;
  }
}

/** Standalone Open tree…: parses saved tree JSON, verifies source BAMs, surfaces any missing-ID warnings. */
export async function openPopoutTreeFileAction(
  treeJson: Record<string, unknown>,
  opts: { merge?: boolean; openActive?: boolean; pathMapping?: Record<string, string> } = {},
): Promise<boolean> {
  const epoch = usePopoutTreeStore.getState().workspaceEpoch;
  treeMutationSeq += 1;
  usePopoutTreeStore.getState().setError(null);
  try {
    const res = await importPopoutTreeApi(treeJson, {
      merge: opts.merge ?? true,
      openActive: opts.openActive ?? false,
      pathMapping: opts.pathMapping,
    });
    if (usePopoutTreeStore.getState().workspaceEpoch !== epoch) return false;
    if (res.closed_dataset_ids?.length) {
      const bStore = useBrowserStore.getState();
      for (const did of res.closed_dataset_ids) bStore.removeDataset(did);
    }
    if (res.tree) {
      usePopoutTreeStore.getState().applyServerTree(res.tree);
      pruneNavAgainstCurrentState();
    }
    if (res.opened_datasets?.length) {
      useBrowserStore.setState(s => {
        const have = new Set(s.datasets.map(d => d.id));
        const added = res.opened_datasets!.filter(d => !have.has(d.id));
        const panels = [...s.panels];
        for (const ds of added) {
          if (!panels.some(p => p.contentType === 'dataset' && p.datasetId === ds.id)) {
            panels.push(makePanelForRestoredDataset(ds, panels));
          }
        }
        return { datasets: [...s.datasets, ...added], panels };
      });
    }
    if (res.warnings?.length || res.total_missing_reads > 0) {
      usePopoutTreeStore.getState().setImportWarnings({
        warnings: res.warnings ?? [],
        totalMissing: res.total_missing_reads ?? 0,
        missingByNode: res.missing_reads_by_node ?? {},
      });
    } else {
      usePopoutTreeStore.getState().setImportWarnings(null);
    }
    return true;
  } catch (err) {
    usePopoutTreeStore.getState().setError(errorText(err));
    return false;
  }
}
