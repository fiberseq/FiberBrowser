/**
 * Pop-out tree API client.
 * All requests flow through `fetchJson` (api/sharedFetch.ts) so activity tracking and guards apply automatically.
 */
import { fetchJson } from './sharedFetch';
import type { Dataset } from '../types/dataset';
import type { MissingNodeSummary, PopoutTreeFolder, PopoutTreeNode, PopoutTreePayload } from '../features/popoutTree/types';

const API_BASE = '/api/popout_tree';

export async function getPopoutTreeApi(
  opts?: { includeMembers?: boolean; quiet?: boolean; signal?: AbortSignal },
): Promise<PopoutTreePayload> {
  const qs = opts?.includeMembers ? '?include_members=true' : '';
  return fetchJson<PopoutTreePayload>(`${API_BASE}${qs}`, {
    signal: opts?.signal,
    ...(opts?.quiet ? { activity: { quiet: true } } : {}),
  });
}

export interface FailedTreeNode {
  node_id: string;
  label: string;
  error: string;
}

export interface OpenTreeNodesResponse {
  success: boolean;
  datasets: Dataset[];
  warnings: string[];
  missing_reads_by_node: Record<string, MissingNodeSummary>;
  failed_nodes?: FailedTreeNode[];
  tree: PopoutTreePayload;
}

export async function openPopoutTreeNodesApi(
  nodeIds: string[],
  opts?: { allowMissing?: boolean; partialOk?: boolean; signal?: AbortSignal },
): Promise<OpenTreeNodesResponse> {
  return fetchJson<OpenTreeNodesResponse>(`${API_BASE}/open`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      node_ids: nodeIds,
      allow_missing: opts?.allowMissing ?? true,
      partial_ok: opts?.partialOk ?? false,
    }),
    signal: opts?.signal,
    activity: { label: 'Opening pop-out dataset…' },
  });
}

export async function patchPopoutTreeNodeApi(
  nodeId: string,
  patch: { custom_name?: string | null; note?: string; folder_id?: string | null },
  opts?: { signal?: AbortSignal },
): Promise<{ success: boolean; node: PopoutTreeNode; dataset?: Dataset; tree: PopoutTreePayload }> {
  return fetchJson(`${API_BASE}/nodes/${encodeURIComponent(nodeId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
    signal: opts?.signal,
    activity: { quiet: true },
  });
}

export async function createPopoutFolderApi(
  name: string,
  parentId?: string | null,
): Promise<{ success: boolean; folder: PopoutTreeFolder; tree: PopoutTreePayload }> {
  return fetchJson(`${API_BASE}/folders`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, ...(parentId ? { parent_id: parentId } : {}) }),
    activity: { quiet: true },
  });
}

export async function updatePopoutFolderApi(
  folderId: string,
  patch: { name?: string; parent_id?: string | null },
): Promise<{ success: boolean; folder: PopoutTreeFolder; tree: PopoutTreePayload }> {
  return fetchJson(`${API_BASE}/folders/${encodeURIComponent(folderId)}`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(patch),
    activity: { quiet: true },
  });
}

export async function deletePopoutFolderApi(
  folderId: string,
): Promise<{ success: boolean; tree: PopoutTreePayload }> {
  return fetchJson(`${API_BASE}/folders/${encodeURIComponent(folderId)}`, {
    method: 'DELETE',
    activity: { quiet: true },
  });
}

export async function setPopoutWindowNameApi(
  windowKey: string,
  name: string | null,
): Promise<{ success: boolean; window_names: Record<string, string>; tree: PopoutTreePayload }> {
  return fetchJson(`${API_BASE}/window_name`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ window_key: windowKey, name }),
    activity: { quiet: true },
  });
}

export interface TrimTreeResponse {
  success: boolean;
  dry_run: boolean;
  mode: 'this' | 'branch';
  freed: { datasets: number; reads: number; cache_bytes: number };
  trimmed_node_ids: string[];
  reparented_node_ids: string[];
  closed_dataset_ids: string[];
  tree?: PopoutTreePayload;
}

export async function trimPopoutTreeApi(
  nodeIds: string[],
  mode: 'this' | 'branch',
  dryRun = false,
): Promise<TrimTreeResponse> {
  return fetchJson<TrimTreeResponse>(`${API_BASE}/trim`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ node_ids: nodeIds, mode, dry_run: dryRun }),
    activity: dryRun ? { quiet: true } : { label: 'Trimming pop-out tree…' },
  });
}

export interface UndoRedoTreeResponse {
  success: boolean;
  direction: 'undo' | 'redo';
  action_label: string;
  restored_datasets: Dataset[];
  closed_dataset_ids: string[];
  warnings: string[];
  failed_nodes?: FailedTreeNode[];
  tree: PopoutTreePayload;
}

export async function undoPopoutTreeApi(): Promise<UndoRedoTreeResponse> {
  return fetchJson<UndoRedoTreeResponse>(`${API_BASE}/undo`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
    activity: { label: 'Undoing pop-out trim…' },
  });
}

export async function redoPopoutTreeApi(): Promise<UndoRedoTreeResponse> {
  return fetchJson<UndoRedoTreeResponse>(`${API_BASE}/redo`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
    activity: { label: 'Redoing pop-out trim…' },
  });
}

export async function exportPopoutTreeApi(opts?: {
  branchNodeId?: string | null;
  includeTwins?: boolean;
}): Promise<Record<string, unknown>> {
  return fetchJson<Record<string, unknown>>(`${API_BASE}/export`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      ...(opts?.branchNodeId ? { branch_node_id: opts.branchNodeId } : {}),
      include_twins: opts?.includeTwins ?? true,
    }),
    activity: { label: 'Saving pop-out tree…' },
  });
}

export interface ImportTreeResponse {
  success: boolean;
  check_only?: boolean;
  nodes_loaded?: number;
  nodes_checked?: number;
  warnings: string[];
  missing_reads_by_node: Record<string, MissingNodeSummary>;
  total_missing_reads: number;
  source_changed_nodes: string[];
  opened_datasets?: Dataset[];
  closed_dataset_ids?: string[];
  failed_nodes?: FailedTreeNode[];
  id_remap?: Record<string, string>;
  tree?: PopoutTreePayload;
}

export async function importPopoutTreeApi(
  tree: Record<string, unknown>,
  opts?: {
    pathMapping?: Record<string, string>;
    merge?: boolean;
    checkOnly?: boolean;
    openActive?: boolean;
    openNodes?: string[];
  },
): Promise<ImportTreeResponse> {
  return fetchJson<ImportTreeResponse>(`${API_BASE}/import`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      tree,
      ...(opts?.pathMapping ? { path_mapping: opts.pathMapping } : {}),
      merge: opts?.merge ?? true,
      check_only: opts?.checkOnly ?? false,
      open_active: opts?.openActive ?? false,
      ...(opts?.openNodes ? { open_nodes: opts.openNodes } : {}),
    }),
    activity: { label: 'Opening pop-out tree…' },
  });
}
