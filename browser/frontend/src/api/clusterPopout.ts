/**
 * Cluster pop-out API client (3.2).
 * All requests go through `fetchJson` (api/sharedFetch.ts) so read filters and the
 * shared activity tracker apply automatically (readFilterGuard & trackedFetch.guard).
 */
import { fetchJson } from './sharedFetch';
import type { Dataset, ReadPoolDescriptor, ReadPoolOrigin } from '../types/dataset';

const API_BASE = '/api';

export interface PopOutSourceSpecPayload {
  source_dataset_id: string;
  source_panel_id?: string | null;
  source_label?: string | null;
  cluster_ids: number[];
  combine: 'union' | 'separate';
  mode: 'follow' | 'freeze';
  membership: 'current' | 'fit';
  include_unassigned?: boolean;
  origin: ReadPoolOrigin;
  assignments?: Record<string, number>;
  fit_assignments?: Record<string, number>;
  read_ids?: string[];
  exclude_read_ids?: string[];
  strand?: 'CT' | 'GA' | null;
  fit_id?: string | null;
  label_space?: string | null;
  fit_model?: Record<string, unknown> | null;
  cluster_labels?: Record<string, string>;
  meta_locus_name?: string | null;
  twin_pair_key?: string | null;
  labels?: string[];
  colors?: string[];
  resolve_refill?: boolean;
  allow_preview?: boolean;
}

export interface PopOutPoolSummary {
  dataset_id: string;
  label: string;
  color: string;
  count: number;
  fit_count: number;
  refill_count: number;
  membership_digest: string;
  read_pool: ReadPoolDescriptor;
  members?: string[];
  starting_members?: string[];
  fit_members?: string[];
  windows?: ReadPoolOrigin[];
  admissions?: Array<{ members: string[]; windows: ReadPoolOrigin[]; policy: Record<string, unknown> }>;
  source_policy?: Record<string, unknown>;
  source_fingerprints?: Array<Record<string, unknown>>;
}

export interface PopOutClustersResponse {
  success: boolean;
  datasets: Dataset[];
  pools: PopOutPoolSummary[];
}

export interface ReadPoolDetailResponse {
  success: boolean;
  dataset_id: string;
  read_pool: ReadPoolDescriptor;
  members?: string[];
  starting_members?: string[];
  fit_members?: string[];
  windows?: ReadPoolOrigin[];
  admissions?: Array<{ members: string[]; windows: ReadPoolOrigin[]; policy: Record<string, unknown> }>;
  source_policy?: Record<string, unknown>;
  source_fingerprints?: Array<Record<string, unknown>>;
}

export interface RefreshReadPoolResponse {
  success: boolean;
  changed: boolean;
  paused?: boolean;
  outside_fitted_region?: boolean;
  dataset: Dataset;
  read_pool: ReadPoolDescriptor;
  added: number;
}

export async function popOutClustersApi(
  body: { sources: PopOutSourceSpecPayload[]; max_created?: number; max_members?: number },
  opts?: { signal?: AbortSignal },
): Promise<PopOutClustersResponse> {
  return fetchJson<PopOutClustersResponse>(`${API_BASE}/datasets/pop_out_clusters`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: opts?.signal,
    activity: { label: 'Creating cluster dataset…' },
  });
}

export async function getReadPoolApi(
  datasetId: string,
  includeMembers = false,
  opts?: { signal?: AbortSignal; quiet?: boolean },
): Promise<ReadPoolDetailResponse> {
  const qs = includeMembers ? '?include_members=true' : '';
  return fetchJson<ReadPoolDetailResponse>(`${API_BASE}/datasets/${encodeURIComponent(datasetId)}/read_pool${qs}`, {
    signal: opts?.signal,
    ...(opts?.quiet ? { activity: { quiet: true } } : {}),
  });
}

export async function refreshReadPoolApi(
  datasetId: string,
  body: {
    chrom?: string;
    start?: number;
    end?: number;
    added_members?: string[];
    read_ids?: string[];
    exclude_read_ids?: string[];
    strand?: 'CT' | 'GA' | null;
    source_fit_id?: string | null;
    reconnect?: boolean;
  },
  opts?: { signal?: AbortSignal },
): Promise<RefreshReadPoolResponse> {
  return fetchJson<RefreshReadPoolResponse>(
    `${API_BASE}/datasets/${encodeURIComponent(datasetId)}/read_pool/refresh`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: opts?.signal,
      activity: { label: 'Updating cluster dataset…', scope: [datasetId] },
    },
  );
}

export async function freezeReadPoolApi(
  datasetId: string,
  opts?: { signal?: AbortSignal },
): Promise<{ success: boolean; dataset: Dataset; read_pool: ReadPoolDescriptor }> {
  return fetchJson(`${API_BASE}/datasets/${encodeURIComponent(datasetId)}/read_pool/freeze`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({}),
    signal: opts?.signal,
    activity: { label: 'Freezing cluster dataset…', scope: [datasetId] },
  });
}

export async function restoreReadPoolApi(
  body: {
    id?: string;
    label?: string;
    color?: string;
    read_pool: ReadPoolDescriptor;
    read_pool_payload: {
      members: string[];
      starting_members?: string[];
      fit_members?: string[];
      windows?: ReadPoolOrigin[];
      source_policy?: Record<string, unknown>;
      source_fingerprints?: Array<Record<string, unknown>> | Record<string, Record<string, unknown>>;
    };
    verify_fingerprints?: boolean;
  },
  opts?: { signal?: AbortSignal },
): Promise<{ success: boolean; dataset: Dataset }> {
  return fetchJson(`${API_BASE}/datasets/read_pool/restore`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: opts?.signal,
    activity: { label: 'Restoring cluster dataset…' },
  });
}
