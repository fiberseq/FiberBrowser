/**
 * Pure pop-out tree data model: twin pairing, window labeling, grouping (window / dataset / folders / none),
 * cross-listing for nested pop-outs fitted at another window, breadcrumbs, Miller columns, list search/filter,
 * and trim-preview calculations.
 */
import type { Dataset, PanelConfig, ReadPoolOrigin } from '../../types';
import { getDatasetDisplayLabel } from '../../utils/datasetLabels';
import type {
  BreadcrumbStep,
  PopoutListSortBy,
  PopoutListStatusFilter,
  PopoutNodeLiveStatus,
  PopoutTreeFolder,
  PopoutTreeGroupBy,
  PopoutTreeNode,
  TreeGroup,
  TrimPreview,
  TwinUnit,
} from './types';

export function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  const kb = bytes / 1024;
  if (kb < 1024) return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`;
  const mb = kb / 1024;
  if (mb < 1024) return `${mb < 10 ? mb.toFixed(1) : Math.round(mb)} MB`;
  const gb = mb / 1024;
  return `${gb.toFixed(2)} GB`;
}

export function formatCoords(win: ReadPoolOrigin | null | undefined): string {
  if (!win || !win.chrom) return '';
  if (win.chrom.startsWith('meta:')) return win.chrom;
  return `${win.chrom}:${Math.round(win.start).toLocaleString()}–${Math.round(win.end).toLocaleString()}`;
}

export function formatCompactCoords(win: ReadPoolOrigin | null | undefined): string {
  if (!win || !win.chrom) return '';
  if (win.chrom.startsWith('meta:')) return win.chrom;
  const fmt = (n: number) => {
    if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
    if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
    return String(Math.round(n));
  };
  return `${win.chrom}:${fmt(win.start)}–${fmt(win.end)}`;
}

export function formatWindowGroupLabel(
  win: ReadPoolOrigin | null | undefined,
  opts: {
    windowKey?: string | null;
    geneLabel?: string | null;
    windowNames?: Record<string, string>;
    metaLocusName?: string | null;
  } = {},
): string {
  const custom = opts.windowKey && opts.windowNames ? opts.windowNames[opts.windowKey] : undefined;
  if (opts.metaLocusName) {
    return custom || opts.metaLocusName;
  }
  const coords = formatCoords(win);
  const prefix = custom || opts.geneLabel || null;
  if (prefix && coords) return `${prefix} · ${coords}`;
  return prefix || coords || 'Unknown window';
}

export function formatShortWindowBadge(
  win: ReadPoolOrigin | null | undefined,
  opts: {
    windowKey?: string | null;
    geneLabel?: string | null;
    windowNames?: Record<string, string>;
    metaLocusName?: string | null;
  } = {},
): string | null {
  const custom = opts.windowKey && opts.windowNames ? opts.windowNames[opts.windowKey] : undefined;
  if (opts.metaLocusName) return custom || opts.metaLocusName;
  if (!win || !win.chrom) return custom || opts.geneLabel || null;
  const prefix = custom || opts.geneLabel || null;
  const compact = formatCompactCoords(win);
  return prefix ? `${prefix} · ${compact}` : compact;
}

export function nodeDisplayName(node: PopoutTreeNode): string {
  return node.custom_name?.trim() || node.label;
}

export function nodeStepName(node: PopoutTreeNode): string {
  if (node.custom_name?.trim()) return node.custom_name.trim();
  if (node.kind === 'source') return node.label;
  return node.step_label?.trim() || node.label;
}

export interface VisibilityContext {
  collapsedRows?: ReadonlySet<number>;
  fullViewPanelId?: string | null;
}

/** Resolve live UI status ('active' | 'minimized' | 'closed') of one node against open datasets & panels (M12). */
export function resolveNodeLiveStatus(
  node: Pick<PopoutTreeNode, 'id' | 'dataset_id' | 'status'>,
  datasets: readonly Pick<Dataset, 'id'>[],
  panels: readonly Pick<PanelConfig, 'id' | 'contentType' | 'datasetId' | 'collapsed' | 'layoutRow'>[],
  vis?: VisibilityContext,
): 'active' | 'minimized' | 'closed' {
  const dsId = node.dataset_id || node.id;
  const open = datasets.some(d => d.id === dsId);
  if (!open) return 'closed';
  const dsPanels = panels.filter(p => p.contentType === 'dataset' && p.datasetId === dsId);
  if (dsPanels.length === 0) return 'minimized';
  const isShown = (p: Pick<PanelConfig, 'id' | 'collapsed' | 'layoutRow'>) =>
    !p.collapsed
    && !(vis?.collapsedRows?.has(p.layoutRow ?? 0))
    && (!vis?.fullViewPanelId || vis.fullViewPanelId === p.id);
  return dsPanels.some(isShown) ? 'active' : 'minimized';
}

function combineStatuses(statuses: Array<'active' | 'minimized' | 'closed'>): PopoutNodeLiveStatus {
  if (statuses.length === 0) return 'closed';
  const uniq = new Set(statuses);
  if (uniq.size === 1) return statuses[0];
  if (uniq.has('active')) return 'active';
  if (uniq.has('minimized') && uniq.has('closed')) return 'mixed';
  return statuses[0];
}

/** Build breadcrumb chain for a dataset (e.g. "Sample › Cluster 3 › Cluster 1"), with fallback to live datasets. */
export function buildBreadcrumbsForDataset(
  datasetId: string,
  treeNodes: Record<string, PopoutTreeNode>,
  datasets: readonly Dataset[],
  panels: readonly PanelConfig[],
  windowNames: Record<string, string> = {},
): BreadcrumbStep[] {
  const dsById = new Map(datasets.map(d => [d.id, d]));
  const chain: BreadcrumbStep[] = [];
  const seen = new Set<string>();

  if (treeNodes[datasetId]) {
    let curId: string | null = datasetId;
    while (curId && !seen.has(curId)) {
      seen.add(curId);
      const node: PopoutTreeNode | undefined = treeNodes[curId];
      if (!node) break;
      const liveDs = dsById.get(node.dataset_id);
      const stepLabel = node.kind === 'source'
        ? (node.custom_name?.trim() || (liveDs ? getDatasetDisplayLabel(liveDs, 24) : node.label))
        : nodeStepName(node);
      chain.push({
        nodeId: node.id,
        datasetId: node.dataset_id,
        label: stepLabel,
        isCurrent: node.id === datasetId,
        status: resolveNodeLiveStatus(node, datasets, panels),
        windowBadge: node.kind === 'popout'
          ? formatShortWindowBadge(node.window, {
            windowKey: node.window_key,
            geneLabel: node.window_gene_label,
            windowNames,
            metaLocusName: node.meta_locus_name,
          })
          : null,
      });
      curId = node.parent_id;
    }
    chain.reverse();
    return chain.length >= 2 ? chain : [];
  }

  // Fallback before tree hydration: walk datasets via read_pool.source_dataset_id.
  const targetDs = dsById.get(datasetId);
  if (!targetDs?.read_pool) return [];
  let curDs: Dataset | undefined = targetDs;
  while (curDs && !seen.has(curDs.id)) {
    seen.add(curDs.id);
    const pool = curDs.read_pool;
    const stepLabel = pool
      ? (pool.step_label
        || (pool.cluster_ids?.length === 1
          ? (pool.cluster_ids[0] === -1 ? 'Unassigned' : `Cluster ${pool.cluster_ids[0]}`)
          : pool.cluster_ids?.length
            ? `Clusters ${pool.cluster_ids.join(' + ')}`
            : getDatasetDisplayLabel(curDs, 24)))
      : getDatasetDisplayLabel(curDs, 24);
    chain.push({
      nodeId: curDs.id,
      datasetId: curDs.id,
      label: stepLabel,
      isCurrent: curDs.id === datasetId,
      status: resolveNodeLiveStatus({ id: curDs.id, dataset_id: curDs.id, status: 'open' }, datasets, panels),
      windowBadge: pool?.origin
        ? formatShortWindowBadge(pool.origin, {
          geneLabel: pool.window_gene_label,
          windowNames,
          metaLocusName: pool.meta_locus_name,
        })
        : null,
    });
    const srcId: string | undefined = pool?.source_dataset_id;
    if (!srcId) break;
    const parentDs = dsById.get(srcId);
    if (!parentDs) {
      // Source dataset is closed; still show its ID as clickable root step.
      chain.push({
        nodeId: srcId,
        datasetId: srcId,
        label: srcId,
        isCurrent: false,
        status: 'closed',
        windowBadge: null,
      });
      break;
    }
    curDs = parentDs;
  }
  chain.reverse();
  return chain.length >= 2 ? chain : [];
}

/**
 * Pair linked twins (nodes sharing a non-null `twin_group_id`) into `TwinUnit`s and assemble the
 * full parent → child → grandchild forest.
 */
export function buildTwinForest(
  nodes: Record<string, PopoutTreeNode>,
  nodeOrder: readonly string[],
  datasets: readonly Dataset[],
  panels: readonly PanelConfig[],
  windowNames: Record<string, string> = {},
  vis?: VisibilityContext,
): {
  unitsById: Record<string, TwinUnit>;
  unitOrder: string[];
  rootUnits: TwinUnit[];
  nodeToUnitId: Record<string, string>;
} {
  const orderedNodes = nodeOrder
    .map(id => nodes[id])
    .filter((n): n is PopoutTreeNode => Boolean(n));
  for (const n of Object.values(nodes)) {
    if (!orderedNodes.some(x => x.id === n.id)) orderedNodes.push(n);
  }

  // Group nodes into units: nodes with same twin_group_id become one TwinUnit.
  const rawBuckets = new Map<string, PopoutTreeNode[]>();
  const unitOrder: string[] = [];
  const nodeToUnitId: Record<string, string> = {};

  for (const node of orderedNodes) {
    const uid = node.kind === 'popout' && node.twin_group_id ? node.twin_group_id : node.id;
    if (!rawBuckets.has(uid)) {
      rawBuckets.set(uid, []);
      unitOrder.push(uid);
    }
    rawBuckets.get(uid)!.push(node);
    nodeToUnitId[node.id] = uid;
  }

  const unitsById: Record<string, TwinUnit> = {};
  for (const uid of unitOrder) {
    const groupNodes = rawBuckets.get(uid)!;
    const primary = groupNodes[0];
    const isTwinPair = groupNodes.length >= 2;
    const statuses = groupNodes.map(n => resolveNodeLiveStatus(n, datasets, panels, vis));
    const displayTitle = isTwinPair
      ? groupNodes.map(n => nodeDisplayName(n)).join(' / ')
      : nodeDisplayName(primary);
    const shortStepLabel = nodeStepName(primary);

    // Resolve parent unit: if parent nodes exist, map to their unitId.
    let parentUnitId: string | null = null;
    if (primary.parent_id && nodeToUnitId[primary.parent_id]) {
      parentUnitId = nodeToUnitId[primary.parent_id];
      if (parentUnitId === uid) parentUnitId = null;
    }

    const wLabel = primary.kind === 'popout'
      ? formatWindowGroupLabel(primary.window, {
        windowKey: primary.window_key,
        geneLabel: primary.window_gene_label,
        windowNames,
        metaLocusName: primary.meta_locus_name,
      })
      : null;
    const wBadge = primary.kind === 'popout'
      ? formatShortWindowBadge(primary.window, {
        windowKey: primary.window_key,
        geneLabel: primary.window_gene_label,
        windowNames,
        metaLocusName: primary.meta_locus_name,
      })
      : null;

    // Deduplicate shared artifact cache bytes within the twin unit.
    const seenArt = new Set<string>();
    let cacheBytes = 0;
    for (const n of groupNodes) {
      if (n.cache_bytes > 0) {
        const k = n.artifact_key || n.id;
        if (!seenArt.has(k)) {
          seenArt.add(k);
          cacheBytes += n.cache_bytes;
        }
      }
    }

    const combinedNotes = [...new Set(groupNodes.map(n => n.note?.trim()).filter(Boolean))].join(' · ');
    const missingReads = groupNodes.reduce((sum, n) => sum + (n.missing_read_ids_count || 0), 0);
    const firstWarn = groupNodes.find(n => n.missing_warning)?.missing_warning ?? null;

    unitsById[uid] = {
      unitId: uid,
      primaryNodeId: primary.id,
      nodeIds: groupNodes.map(n => n.id),
      nodes: groupNodes,
      kind: primary.kind,
      isTwinPair,
      displayTitle,
      shortStepLabel,
      color: primary.color,
      status: combineStatuses(statuses),
      totalReads: groupNodes.reduce((sum, n) => sum + (n.count || 0), 0),
      cacheBytes,
      depth: 0,
      parentUnitId,
      rootDatasetIds: [...new Set(groupNodes.map(n => n.root_dataset_id))],
      window: primary.window,
      windowKey: primary.window_key,
      windowLabel: wLabel,
      windowBadge: wBadge,
      metaLocusName: primary.meta_locus_name,
      differentWindowFromParent: false,
      folderId: primary.folder_id ?? groupNodes.find(n => n.folder_id)?.folder_id ?? null,
      note: combinedNotes,
      createdAt: primary.created_at,
      missingReads,
      missingWarning: firstWarn,
      breadcrumbText: displayTitle,
      children: [],
    };
  }

  // Link parent -> children and compute depth, breadcrumbs, and different-window flags.
  const rootUnits: TwinUnit[] = [];
  for (const uid of unitOrder) {
    const unit = unitsById[uid];
    if (unit.parentUnitId && unitsById[unit.parentUnitId]) {
      const parent = unitsById[unit.parentUnitId];
      parent.children.push(unit);
    } else {
      rootUnits.push(unit);
    }
  }

  const assignMeta = (unit: TwinUnit, depth: number, ancestorWindowKey: string | null, trail: string[]) => {
    unit.depth = depth;
    const step = unit.kind === 'source'
      ? unit.displayTitle
      : (unit.isTwinPair ? `${unit.shortStepLabel}` : unit.shortStepLabel);
    const nextTrail = [...trail, step];
    unit.breadcrumbText = nextTrail.join(' › ');
    if (unit.kind === 'popout' && ancestorWindowKey && unit.windowKey && unit.windowKey !== ancestorWindowKey) {
      unit.differentWindowFromParent = true;
    }
    const nextWinKey = unit.windowKey || ancestorWindowKey;
    for (const child of unit.children) {
      assignMeta(child, depth + 1, nextWinKey, nextTrail);
    }
  };
  for (const r of rootUnits) assignMeta(r, 0, r.windowKey, []);

  return { unitsById, unitOrder, rootUnits, nodeToUnitId };
}

function cloneSubtreeForWindow(
  unit: TwinUnit,
  targetWindowKey: string | null,
  overrides: Partial<TwinUnit> = {},
): TwinUnit {
  return {
    ...unit,
    ...overrides,
    children: unit.children
      .filter(c => !targetWindowKey || !c.windowKey || c.windowKey === targetWindowKey)
      .map(c => cloneSubtreeForWindow(c, targetWindowKey)),
  };
}

function cloneSubtreeForFolder(
  unit: TwinUnit,
  targetFolderId: string | null,
  folderById: ReadonlyMap<string, PopoutTreeFolder>,
): TwinUnit {
  const resolveFid = (u: TwinUnit) => (u.folderId && folderById.has(u.folderId) ? u.folderId : null);
  return {
    ...unit,
    children: unit.children
      .filter(c => resolveFid(c) === targetFolderId)
      .map(c => cloneSubtreeForFolder(c, targetFolderId, folderById)),
  };
}

function cloneSubtreeForDataset(unit: TwinUnit, rootDatasetId: string): TwinUnit {
  return {
    ...unit,
    children: unit.children
      .filter(c => c.rootDatasetIds.includes(rootDatasetId))
      .map(c => cloneSubtreeForDataset(c, rootDatasetId)),
  };
}

/**
 * Group the pop-out forest according to `groupBy`:
 * - `'window'` (default): grouped by the genomic window clustering was fitted at (or BED name for meta-locus).
 *   Nested pop-outs fitted at another window stay under their parent with a window badge AND are cross-listed
 *   under that other window's group (including their same-window descendants; M15)!
 * - `'dataset'`: grouped by root source dataset (preserving secondary-source twin & child lineage; M15).
 * - `'folders'`: grouped by user folders (nested) + Unfiled, with folder-scoped children (M16).
 * - `'none'`: single flat forest of roots.
 */
export function buildTreeGroups(
  nodes: Record<string, PopoutTreeNode>,
  nodeOrder: readonly string[],
  folders: readonly PopoutTreeFolder[],
  windowNames: Record<string, string>,
  datasets: readonly Dataset[],
  panels: readonly PanelConfig[],
  groupBy: PopoutTreeGroupBy,
  vis?: VisibilityContext,
): TreeGroup[] {
  const { unitsById, unitOrder, rootUnits } = buildTwinForest(nodes, nodeOrder, datasets, panels, windowNames, vis);
  const popoutUnits = unitOrder.map(id => unitsById[id]).filter(u => u.kind === 'popout');
  if (popoutUnits.length === 0 && folders.length === 0) return [];

  if (groupBy === 'none') {
    return [{
      id: 'all',
      kind: 'all',
      label: 'All pop-outs',
      roots: rootUnits.filter(u => u.kind === 'popout' || u.children.length > 0),
      crossListed: [],
    }];
  }

  if (groupBy === 'dataset') {
    const groups: TreeGroup[] = [];
    const seenUnitIds = new Set<string>();
    const sourceUnits = unitOrder.map(id => unitsById[id]).filter(u => u.kind === 'source');
    const topPopouts = popoutUnits.filter(u => !u.parentUnitId || unitsById[u.parentUnitId]?.kind === 'source');

    for (const src of sourceUnits) {
      const matchingTop = topPopouts.filter(u => u.rootDatasetIds.includes(src.primaryNodeId));
      if (matchingTop.length === 0) continue;
      matchingTop.forEach(u => seenUnitIds.add(u.unitId));
      groups.push({
        id: `ds:${src.unitId}`,
        kind: 'dataset',
        label: src.displayTitle,
        color: src.color,
        roots: matchingTop.map(u => cloneSubtreeForDataset(u, src.primaryNodeId)),
        crossListed: [],
      });
    }
    const orphanPopouts = topPopouts.filter(u => !seenUnitIds.has(u.unitId));
    if (orphanPopouts.length > 0) {
      groups.push({
        id: 'ds:other',
        kind: 'dataset',
        label: 'Other pop-outs',
        roots: orphanPopouts,
        crossListed: [],
      });
    }
    return groups;
  }

  if (groupBy === 'folders') {
    const folderById = new Map(folders.map(f => [f.id, f]));
    const assignedToFolder = new Map<string, TwinUnit[]>();
    const unfiled: TwinUnit[] = [];

    // Place top-level pop-out branches (or explicitly moved children) in their folder,
    // projecting ONLY children that belong to that same folder so moved children are never duplicated (M16).
    for (const u of popoutUnits) {
      const fid = u.folderId && folderById.has(u.folderId) ? u.folderId : null;
      const parentUnit = u.parentUnitId ? unitsById[u.parentUnitId] : null;
      const parentFid = parentUnit && parentUnit.folderId && folderById.has(parentUnit.folderId) ? parentUnit.folderId : null;
      const parentSameFolder = Boolean(parentUnit && parentUnit.kind === 'popout' && parentFid === fid);
      if (parentSameFolder) continue;
      const projected = cloneSubtreeForFolder(u, fid, folderById);
      if (fid) {
        const list = assignedToFolder.get(fid) ?? [];
        list.push(projected);
        assignedToFolder.set(fid, list);
      } else {
        unfiled.push(projected);
      }
    }

    const buildFolderGroup = (folder: PopoutTreeFolder): TreeGroup => {
      const childFolders = folders.filter(f => f.parent_id === folder.id);
      return {
        id: `folder:${folder.id}`,
        kind: 'folder',
        label: folder.name,
        folderId: folder.id,
        folderParentId: folder.parent_id,
        roots: assignedToFolder.get(folder.id) ?? [],
        crossListed: [],
        subgroups: childFolders.map(buildFolderGroup),
      };
    };

    const topFolders = folders.filter(f => !f.parent_id || !folderById.has(f.parent_id));
    const groups: TreeGroup[] = topFolders.map(buildFolderGroup);
    if (unfiled.length > 0 || groups.length === 0) {
      groups.push({
        id: 'folder:unfiled',
        kind: 'unfiled',
        label: 'Unfiled',
        folderId: null,
        roots: unfiled,
        crossListed: [],
      });
    }
    return groups;
  }

  // Default grouping: 'window' — grouped by the genomic window clustering was fitted at (or BED name for meta-locus).
  const groupMap = new Map<string, TreeGroup>();
  const ensureWindowGroup = (unit: TwinUnit): TreeGroup => {
    const wkey = unit.windowKey || 'unknown';
    let grp = groupMap.get(wkey);
    if (!grp) {
      const label = formatWindowGroupLabel(unit.window, {
        windowKey: unit.windowKey,
        geneLabel: unit.nodes[0]?.window_gene_label,
        windowNames,
        metaLocusName: unit.metaLocusName,
      });
      grp = {
        id: `win:${wkey}`,
        kind: 'window',
        label,
        subtitle: unit.metaLocusName ? 'Meta-locus BED' : (unit.window ? formatCoords(unit.window) : null),
        windowKey: unit.windowKey,
        window: unit.window,
        metaLocusName: unit.metaLocusName,
        roots: [],
        crossListed: [],
      };
      groupMap.set(wkey, grp);
    }
    return grp;
  };

  // Top-level pop-outs (direct children of a source dataset or unparented pop-outs) anchor their window group.
  const topPopouts = popoutUnits.filter(u => !u.parentUnitId || unitsById[u.parentUnitId]?.kind === 'source');
  for (const top of topPopouts) {
    const grp = ensureWindowGroup(top);
    grp.roots.push(top);

    // Walk descendants: any nested pop-out fitted at a DIFFERENT window stays under its parent (with windowBadge)
    // AND is cross-listed under its own window group along with its same-window descendants (M15)!
    const walk = (node: TwinUnit, homeWindowKey: string | null) => {
      for (const ch of node.children) {
        if (ch.kind === 'popout' && ch.windowKey && ch.windowKey !== homeWindowKey) {
          const targetGrp = ensureWindowGroup(ch);
          const alreadyListed = targetGrp.roots.some(r => r.unitId === ch.unitId)
            || targetGrp.crossListed.some(r => r.unitId === ch.unitId);
          if (!alreadyListed) {
            targetGrp.crossListed.push(cloneSubtreeForWindow(ch, ch.windowKey, {
              isCrossListed: true,
              crossListOrigin: node.breadcrumbText,
            }));
          }
        }
        walk(ch, ch.windowKey || homeWindowKey);
      }
    };
    walk(top, top.windowKey);
  }

  return [...groupMap.values()];
}

/** Flat searchable, filterable, sortable list of pop-out TwinUnits (for List view). */
export function filterAndSortListUnits(
  nodes: Record<string, PopoutTreeNode>,
  nodeOrder: readonly string[],
  folders: readonly PopoutTreeFolder[],
  windowNames: Record<string, string>,
  datasets: readonly Dataset[],
  panels: readonly PanelConfig[],
  opts: {
    query?: string;
    statusFilter?: PopoutListStatusFilter;
    sortBy?: PopoutListSortBy;
    vis?: VisibilityContext;
  } = {},
): TwinUnit[] {
  const { unitsById, unitOrder } = buildTwinForest(nodes, nodeOrder, datasets, panels, windowNames, opts.vis);
  const folderNames = new Map(folders.map(f => [f.id, f.name]));
  const q = (opts.query ?? '').trim().toLowerCase();
  const statusFilter = opts.statusFilter ?? 'all';
  const sortBy = opts.sortBy ?? 'recent';

  let list = unitOrder
    .map(id => unitsById[id])
    .filter(u => u.kind === 'popout');

  if (statusFilter !== 'all') {
    list = list.filter(u => {
      if (statusFilter === 'active') return u.status === 'active';
      if (statusFilter === 'minimized') return u.status === 'minimized' || u.status === 'mixed';
      return u.status === 'closed';
    });
  }

  if (q) {
    list = list.filter(u => {
      const hay = [
        u.displayTitle,
        u.shortStepLabel,
        u.breadcrumbText,
        u.note,
        u.windowLabel ?? '',
        u.windowBadge ?? '',
        u.metaLocusName ?? '',
        u.folderId ? (folderNames.get(u.folderId) ?? '') : '',
        ...u.nodes.map(n => `${n.label} ${n.custom_name ?? ''} ${n.window_gene_label ?? ''}`),
      ].join(' ').toLowerCase();
      return hay.includes(q);
    });
  }

  const sorted = [...list];
  if (sortBy === 'name') {
    sorted.sort((a, b) => a.displayTitle.localeCompare(b.displayTitle));
  } else if (sortBy === 'reads') {
    sorted.sort((a, b) => b.totalReads - a.totalReads || a.displayTitle.localeCompare(b.displayTitle));
  } else if (sortBy === 'depth') {
    sorted.sort((a, b) => a.depth - b.depth || a.displayTitle.localeCompare(b.displayTitle));
  } else {
    // 'recent': newest first
    sorted.sort((a, b) => b.createdAt.localeCompare(a.createdAt));
  }
  return sorted;
}

export interface MillerColumn {
  title: string;
  items: Array<{
    key: string;
    label: string;
    subtitle?: string | null;
    unit?: TwinUnit;
    group?: TreeGroup;
    hasChildren: boolean;
    selected: boolean;
  }>;
}

/** Build Finder-style Miller columns for the Columns view given the current selection path. */
export function buildMillerColumns(
  groups: readonly TreeGroup[],
  selectedPath: readonly string[],
): { columns: MillerColumn[]; selectedUnit: TwinUnit | null } {
  const columns: MillerColumn[] = [];
  if (groups.length === 0) return { columns, selectedUnit: null };

  const flattenGroupRoots = (g: TreeGroup): TwinUnit[] => [
    ...g.roots,
    ...g.crossListed,
    ...(g.subgroups ? g.subgroups.flatMap(flattenGroupRoots) : []),
  ];

  // If single 'all' group (grouping === 'none'), start directly with root units in Column 0.
  let currentUnits: TwinUnit[] = [];
  let pathIdx = 0;

  if (groups.length === 1 && groups[0].kind === 'all') {
    currentUnits = groups[0].roots;
  } else {
    const selectedGroupId = selectedPath[0] && groups.some(g => g.id === selectedPath[0])
      ? selectedPath[0]
      : groups[0].id;
    const selectedGroup = groups.find(g => g.id === selectedGroupId) ?? groups[0];
    columns.push({
      title: 'Groups',
      items: groups.map(g => {
        const items = flattenGroupRoots(g);
        return {
          key: g.id,
          label: g.label,
          subtitle: `${items.length} item${items.length === 1 ? '' : 's'}`,
          group: g,
          hasChildren: items.length > 0,
          selected: g.id === selectedGroup.id,
        };
      }),
    });
    currentUnits = flattenGroupRoots(selectedGroup);
    pathIdx = 1;
  }

  let selectedUnit: TwinUnit | null = null;
  let colDepth = 0;
  while (currentUnits.length > 0 && colDepth < 8) {
    const selKey = selectedPath[pathIdx];
    const match = currentUnits.find(u => u.unitId === selKey) ?? (colDepth === 0 ? currentUnits[0] : null);
    columns.push({
      title: colDepth === 0 ? 'Pop-outs' : `Level ${colDepth + 1}`,
      items: currentUnits.map(u => ({
        key: u.unitId,
        label: u.displayTitle,
        subtitle: `${u.totalReads.toLocaleString()} reads`,
        unit: u,
        hasChildren: u.children.length > 0,
        selected: match?.unitId === u.unitId,
      })),
    });
    if (!match) break;
    selectedUnit = match;
    currentUnits = match.children;
    pathIdx += 1;
    colDepth += 1;
  }

  return { columns, selectedUnit };
}

/** Client-side exact trim preview (datasets + reads + unique cache disk freed + re-parented children). */
export function computeTrimPreview(
  nodes: Record<string, PopoutTreeNode>,
  nodeOrder: readonly string[],
  nodeIds: readonly string[],
  mode: 'this' | 'branch',
): TrimPreview {
  const valid = nodeIds.filter(id => Boolean(nodes[id]));
  const rawSet = new Set<string>(valid);
  if (mode === 'branch') {
    const childrenOf = new Map<string, string[]>();
    for (const n of Object.values(nodes)) {
      if (n.parent_id) {
        const list = childrenOf.get(n.parent_id) ?? [];
        list.push(n.id);
        childrenOf.set(n.parent_id, list);
      }
    }
    const stack = [...valid];
    while (stack.length) {
      const cur = stack.pop()!;
      for (const ch of childrenOf.get(cur) ?? []) {
        if (!rawSet.has(ch)) {
          rawSet.add(ch);
          stack.push(ch);
        }
      }
    }
  }

  const trimmedPopouts = new Set([...rawSet].filter(id => nodes[id]?.kind === 'popout'));
  const reparentedNodeIds: string[] = [];
  for (const n of Object.values(nodes)) {
    if (trimmedPopouts.has(n.id) || n.kind !== 'popout') continue;
    if (n.parent_id && trimmedPopouts.has(n.parent_id)) reparentedNodeIds.push(n.id);
  }

  const survivingArtifacts = new Set<string>();
  for (const n of Object.values(nodes)) {
    if (!trimmedPopouts.has(n.id) && n.status === 'open' && n.artifact_key) {
      survivingArtifacts.add(n.artifact_key);
    }
  }

  let reads = 0;
  let cacheBytes = 0;
  const freedArtifacts = new Set<string>();
  const trimmedNodeIds: string[] = [];
  for (const id of nodeOrder) {
    if (!trimmedPopouts.has(id)) continue;
    const n = nodes[id];
    trimmedNodeIds.push(id);
    reads += n.count || 0;
    if (n.cache_bytes > 0) {
      const akey = n.artifact_key || n.id;
      if (!survivingArtifacts.has(akey) && !freedArtifacts.has(akey)) {
        freedArtifacts.add(akey);
        cacheBytes += n.cache_bytes;
      }
    }
  }

  return {
    mode,
    datasets: trimmedNodeIds.length,
    reads,
    cacheBytes,
    trimmedNodeIds,
    reparentedNodeIds,
  };
}
