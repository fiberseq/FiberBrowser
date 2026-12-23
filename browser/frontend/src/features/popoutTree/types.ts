import type { ReadPoolOrigin } from '../../types/dataset';

export type PopoutTreeViewMode = 'tree' | 'folders' | 'columns' | 'list';
export type PopoutTreeGroupBy = 'window' | 'dataset' | 'folders' | 'none';
export type PopoutNodeLiveStatus = 'active' | 'minimized' | 'closed' | 'mixed';
export type PopoutListStatusFilter = 'all' | 'active' | 'minimized' | 'closed';
export type PopoutListSortBy = 'recent' | 'name' | 'reads' | 'depth';

export interface PopoutTreeRecipe {
  kind?: string;
  source_dataset_id?: string | null;
  source_panel_id?: string | null;
  origin?: ReadPoolOrigin | null;
  fitted_region?: ReadPoolOrigin | null;
  fit_id?: string | null;
  fit_revision?: string | null;
  label_space?: string | null;
  strand?: 'CT' | 'GA' | null;
  panel_genome_key?: string | null;
  cluster_ids?: number[];
  cluster_labels?: Record<string, string>;
  mode?: 'follow' | 'freeze';
  membership?: 'current' | 'fit';
  meta_locus_name?: string | null;
  peak_count?: number;
  peak_regions?: Array<Record<string, unknown>> | null;
  source_policy?: Record<string, unknown>;
}

export interface PopoutTreeNode {
  id: string;
  kind: 'source' | 'popout';
  dataset_id: string;
  parent_id: string | null;
  root_dataset_id: string;
  twin_group_id: string | null;
  label: string;
  custom_name: string | null;
  note: string;
  color: string;
  folder_id: string | null;
  created_at: string;
  window: ReadPoolOrigin | null;
  window_key: string | null;
  window_gene_label: string | null;
  meta_locus_name: string | null;
  cluster_ids: number[];
  cluster_labels: Record<string, string>;
  step_label: string;
  mode: 'follow' | 'freeze' | null;
  membership: 'current' | 'fit' | null;
  count: number;
  fit_count: number;
  refill_count: number;
  membership_digest: string;
  recipe: PopoutTreeRecipe | null;
  source_paths: string[];
  status: 'open' | 'closed';
  cache_bytes: number;
  cache_materialized: boolean;
  artifact_key?: string | null;
  missing_read_ids_count: number;
  expected_read_ids_count: number;
  missing_warning: string | null;
}

export interface PopoutTreeFolder {
  id: string;
  name: string;
  parent_id: string | null;
  created_at: string;
}

export interface PopoutTreePayload {
  success: boolean;
  schema?: string;
  nodes: Record<string, PopoutTreeNode>;
  node_order: string[];
  folders: PopoutTreeFolder[];
  window_names: Record<string, string>;
  total_cache_bytes: number;
  can_undo: boolean;
  can_redo: boolean;
  undo_label: string | null;
  redo_label: string | null;
}

/** A single node or linked-twin pair (e.g. WT · C3 / KO · C3), rendered as a paired unit in every view. */
export interface TwinUnit {
  unitId: string;
  primaryNodeId: string;
  nodeIds: string[];
  nodes: PopoutTreeNode[];
  kind: 'source' | 'popout';
  isTwinPair: boolean;
  displayTitle: string;
  shortStepLabel: string;
  color: string;
  status: PopoutNodeLiveStatus;
  totalReads: number;
  cacheBytes: number;
  depth: number;
  parentUnitId: string | null;
  rootDatasetIds: string[];
  window: ReadPoolOrigin | null;
  windowKey: string | null;
  windowLabel: string | null;
  windowBadge: string | null;
  metaLocusName: string | null;
  differentWindowFromParent: boolean;
  folderId: string | null;
  note: string;
  createdAt: string;
  missingReads: number;
  missingWarning: string | null;
  breadcrumbText: string;
  /** True when shown under a secondary window group because a nested pop-out was fitted at another window. */
  isCrossListed?: boolean;
  crossListOrigin?: string | null;
  children: TwinUnit[];
}

export interface TreeGroup {
  id: string;
  kind: 'window' | 'dataset' | 'folder' | 'unfiled' | 'all';
  label: string;
  subtitle?: string | null;
  /** Editable window key when kind === 'window'. */
  windowKey?: string | null;
  window?: ReadPoolOrigin | null;
  metaLocusName?: string | null;
  /** Folder metadata when kind === 'folder'. */
  folderId?: string | null;
  folderParentId?: string | null;
  color?: string | null;
  roots: TwinUnit[];
  /** Cross-listed nested units fitted at this window (shown under this window group as well as under their parent). */
  crossListed: TwinUnit[];
  subgroups?: TreeGroup[];
}

export interface BreadcrumbStep {
  nodeId: string;
  datasetId: string;
  label: string;
  isCurrent: boolean;
  status: PopoutNodeLiveStatus;
  windowBadge: string | null;
}

export interface TrimPreview {
  mode: 'this' | 'branch';
  datasets: number;
  reads: number;
  cacheBytes: number;
  trimmedNodeIds: string[];
  reparentedNodeIds: string[];
}

export interface TreeNavEntry {
  activeDatasetIds: string[];
  label: string;
  timestamp: number;
}

export interface MissingNodeSummary {
  label: string;
  missing: number;
  expected: number;
  available: number;
  source_changed: boolean;
  source_missing: boolean;
  warning: string | null;
}
