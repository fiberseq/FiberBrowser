/**
 * Typed HTTP client for Checkpoints (Phase 1 + Phase 2).
 *
 * Covers checkpoint CRUD, metadata updates (rename/description/pin), branching,
 * lightweight comparison, thumbnails, configurable limits, durable crash recovery,
 * persisted project management, and workspace revision/hydration endpoints.
 */
import { fetchApiResponse } from './sharedFetch';
import { referenceHeaders, underReference, type ServerReference } from '../utils/referenceContract';
import { labSessionHeaders } from '../utils/labServer';
import { withSandboxParam } from '../utils/sandbox';
import { collectCheckpointState } from '../features/checkpoints/capture';
import {
  acknowledgeHydrationOnce,
  runCoordinatedHydration,
  type CheckpointHydrationPayload,
  type CheckpointVerificationReport,
} from '../features/checkpoints/restore';
import {
  getObservedWorkspaceGeneration,
  getWorkspaceGeneration,
  observeWorkspaceGeneration,
  workspaceGenerationHeaders,
} from '../features/checkpoints/workspaceGeneration';
import { captureWorkspaceThumbnail } from '../features/checkpoints/thumbnail';

const API_BASE = '/api';
export const PROJECT_ID_HEADER = 'X-FiberBrowser-Project-Id';

function checkpointHeaders(extra: Record<string, string> = {}, expectedProjectId?: string | null): Record<string, string> {
  return {
    ...labSessionHeaders(),
    ...(expectedProjectId ? { [PROJECT_ID_HEADER]: expectedProjectId } : {}),
    ...extra,
  };
}

export interface CheckpointLimits {
  max_manual_checkpoints: number;
  max_auto_checkpoints: number;
  auto_retention_days: number;
  max_project_bytes: number;
}

export interface CheckpointDatasetBrief {
  id: string;
  label: string;
  color?: string | null;
  is_popout?: boolean;
}

export interface CheckpointPopoutDetail {
  id: string;
  label: string;
  count: number;
  mode: string;
  membership_digest?: string | null;
}

export interface CheckpointSummary {
  dataset_count?: number;
  panel_count?: number;
  popout_count?: number;
  cluster_fit_count?: number;
  cluster_method?: string | null;
  cluster_k?: number | null;
  cluster_count?: number;
  visible_clusters?: Record<string, number[]>;
  refill_active?: boolean;
  refill_panel_count?: number;
  refill_max_distance?: number | null;
  refill_added_total?: number;
  plot_count?: number;
  genome?: string | null;
  fasta_name?: string | null;
  locus?: string | null;
  capture_mode?: string;
  displayed_panel_counts?: Record<string, number>;
  datasets?: CheckpointDatasetBrief[];
  popout_details?: CheckpointPopoutDetail[];
  filtered_panel_count?: number;
  excluded_reads_count?: number;
  min_footprints?: number | null;
  quality_filter_count?: number;
  workspace_view?: string;
  has_external_files?: boolean;
  category_digests?: Record<string, string>;
  [key: string]: unknown;
}

export interface CheckpointRecord {
  id: string;
  project_id: string;
  name: string;
  description?: string | null;
  reason?: string | null;
  created_at: string;
  updated_at: string;
  kind: 'manual' | 'automatic' | 'recovery' | string;
  parent_id?: string | null;
  thumbnail_ref?: string | null;
  content_digest?: string;
  summary: CheckpointSummary;
  logical_bytes: number;
  stored_bytes: number;
  pinned: boolean;
}

export interface CheckpointRecoveryRecord {
  schema?: string;
  project_id: string;
  updated_at: string;
  boot_id?: string | null;
  active_checkpoint_id?: string | null;
  workspace_generation?: number | null;
  thumbnail_ref?: string | null;
  content_digest?: string | null;
  summary: CheckpointSummary;
  logical_bytes?: number;
}

export interface CheckpointProjectInfo {
  project_id: string;
  name?: string | null;
  checkpoint_count: number;
  manual_count: number;
  auto_count: number;
  has_recovery: boolean;
  recovery_updated_at?: string | null;
  recovery_summary?: CheckpointSummary | null;
  updated_at: string;
  is_last?: boolean;
}

export interface CheckpointRecoveryStatus {
  success: boolean;
  project_id: string | null;
  launch: {
    boot_id: string;
    previous_exit: string;
    previous_boot_id: string | null;
    started?: number;
  };
  recovery: CheckpointRecoveryRecord | null;
  checkpoints_count: number;
  projects: CheckpointProjectInfo[];
}

export interface CheckpointListResponse {
  success: boolean;
  project_id: string;
  active_checkpoint_id: string | null;
  workspace_generation: number;
  checkpoint_revision: number;
  physical_bytes: number;
  limits?: CheckpointLimits;
  manual_count?: number;
  auto_count?: number;
  recovery?: CheckpointRecoveryRecord | null;
  checkpoints: CheckpointRecord[];
}

export interface CheckpointCreateResult {
  success: boolean;
  checkpoint: CheckpointRecord;
  deduplicated?: boolean;
  protection_token?: string | null;
  workspace_generation: number;
  checkpoint_revision: number;
}

export interface BrowserAckResult {
  accepted: boolean;
  stale?: boolean;
  error?: string;
}

export interface CheckpointRestoreResult {
  success: boolean;
  stale?: boolean;
  checkpoint: CheckpointRecord;
  workspace_generation: number;
  verification: CheckpointVerificationReport;
  payload: CheckpointHydrationPayload;
}

export interface CheckpointComparisonRow {
  key: string;
  label: string;
  left: string;
  right: string;
  changed: boolean;
}

export interface CheckpointComparison {
  left: {
    id: string;
    name: string;
    created_at: string;
    kind: string;
    thumbnail_ref?: string | null;
  };
  right: {
    id: string;
    name: string;
    created_at: string;
    kind: string;
    thumbnail_ref?: string | null;
  };
  identical: boolean;
  changed_count: number;
  rows: CheckpointComparisonRow[];
}

export interface CheckpointSettingsResponse {
  success: boolean;
  project_id: string;
  limits: CheckpointLimits;
  physical_bytes: number;
  manual_count?: number;
  auto_count?: number;
  evicted_ids?: string[];
  checkpoint_revision?: number;
}

export interface CheckpointApiError extends Error {
  status?: number;
  code?: string;
  category?: string;
  remediation?: string;
  details?: Record<string, unknown>;
  body?: Record<string, unknown> | null;
}

async function parseError(response: Response, fallback: string): Promise<CheckpointApiError> {
  let body: Record<string, unknown> | null = null;
  try {
    body = await response.clone().json();
  } catch { /* non-JSON */ }
  const nestedDetail =
    body?.detail && typeof body.detail === 'object' ? (body.detail as Record<string, unknown>) : null;
  const msg = String(
    body?.message
    ?? nestedDetail?.message
    ?? (typeof body?.detail === 'string' ? body.detail : undefined)
    ?? body?.error
    ?? `${fallback}: HTTP ${response.status}`,
  );
  const code = body?.code
    ? String(body.code)
    : (nestedDetail?.code
      ? String(nestedDetail.code)
      : (body?.error ? String(body.error) : undefined));
  const category = body?.category
    ? String(body.category)
    : (nestedDetail?.category ? String(nestedDetail.category) : undefined);
  const remediation = body?.remediation
    ? String(body.remediation)
    : (nestedDetail?.remediation ? String(nestedDetail.remediation) : undefined);
  const details =
    body?.details && typeof body.details === 'object'
      ? (body.details as Record<string, unknown>)
      : (nestedDetail?.details && typeof nestedDetail.details === 'object'
        ? (nestedDetail.details as Record<string, unknown>)
        : undefined);
  return Object.assign(new Error(msg), {
    status: response.status,
    code,
    category,
    remediation,
    details,
    body,
  });
}

export function checkpointThumbnailUrl(
  checkpointId: string,
  thumbnailRef?: string | null,
  projectId?: string | null,
): string {
  const base = `${API_BASE}/checkpoints/${encodeURIComponent(checkpointId)}/thumbnail`;
  const params = new URLSearchParams();
  if (thumbnailRef) params.set('v', thumbnailRef);
  if (projectId) params.set('project_id', projectId);
  const qs = params.toString();
  return withSandboxParam(qs ? `${base}?${qs}` : base);
}

export async function listCheckpoints(): Promise<CheckpointListResponse> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints`, {
    method: 'GET',
    headers: checkpointHeaders(),
  });
  if (!response.ok) throw await parseError(response, 'List checkpoints failed');
  const data = (await response.json()) as CheckpointListResponse;
  // Metadata refresh only OBSERVES server generation; never marks an unhydrated generation applied!
  if (typeof data.workspace_generation === 'number') observeWorkspaceGeneration(data.workspace_generation);
  return data;
}

export async function getCheckpoint(checkpointId: string, expectedProjectId?: string | null): Promise<Record<string, unknown>> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/${encodeURIComponent(checkpointId)}`, {
    method: 'GET',
    headers: checkpointHeaders({}, expectedProjectId),
  });
  if (!response.ok) throw await parseError(response, 'Get checkpoint failed');
  return response.json();
}

export async function updateCheckpoint(
  checkpointId: string,
  patch: { name?: string; description?: string | null; pinned?: boolean; expectedProjectId?: string | null },
): Promise<{ success: boolean; checkpoint: CheckpointRecord; checkpoint_revision: number }> {
  const { expectedProjectId, ...body } = patch;
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/${encodeURIComponent(checkpointId)}`, {
    method: 'PATCH',
    headers: checkpointHeaders({ 'Content-Type': 'application/json' }, expectedProjectId),
    body: JSON.stringify({
      ...body,
      ...(expectedProjectId ? { expected_project_id: expectedProjectId } : {}),
    }),
  });
  if (!response.ok) throw await parseError(response, 'Update checkpoint failed');
  return response.json();
}

export async function deleteCheckpoint(
  checkpointId: string,
  expectedProjectId?: string | null,
): Promise<Record<string, unknown>> {
  const qs = expectedProjectId ? `?project_id=${encodeURIComponent(expectedProjectId)}` : '';
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/${encodeURIComponent(checkpointId)}${qs}`, {
    method: 'DELETE',
    headers: checkpointHeaders({}, expectedProjectId),
  });
  if (!response.ok) throw await parseError(response, 'Delete checkpoint failed');
  return response.json();
}

export async function compareCheckpoints(
  leftId: string,
  rightId: string,
  expectedProjectId?: string | null,
): Promise<{ success: boolean; comparison: CheckpointComparison }> {
  const params = new URLSearchParams({ left: leftId, right: rightId });
  if (expectedProjectId) params.set('project_id', expectedProjectId);
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/compare?${params.toString()}`, {
    method: 'GET',
    headers: checkpointHeaders({}, expectedProjectId),
  });
  if (!response.ok) throw await parseError(response, 'Compare checkpoints failed');
  return response.json();
}

export async function getCheckpointSettings(): Promise<CheckpointSettingsResponse> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/settings`, {
    method: 'GET',
    headers: checkpointHeaders(),
  });
  if (!response.ok) throw await parseError(response, 'Get checkpoint settings failed');
  return response.json();
}

export async function updateCheckpointSettings(
  patch: Partial<CheckpointLimits> & { expectedProjectId?: string | null },
): Promise<CheckpointSettingsResponse> {
  const { expectedProjectId, ...body } = patch;
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/settings`, {
    method: 'PATCH',
    headers: checkpointHeaders({ 'Content-Type': 'application/json' }, expectedProjectId),
    body: JSON.stringify({
      ...body,
      ...(expectedProjectId ? { expected_project_id: expectedProjectId } : {}),
    }),
  });
  if (!response.ok) throw await parseError(response, 'Update checkpoint settings failed');
  return response.json();
}

export async function prepareCheckpointRestore(
  checkpointId: string,
  options: {
    pathMapping?: Record<string, string>;
    expectedGeneration?: number;
    expectedProjectId?: string | null;
    protectionToken?: string | null;
  } = {},
): Promise<Record<string, unknown>> {
  const response = await fetchApiResponse(
    `${API_BASE}/checkpoints/${encodeURIComponent(checkpointId)}/prepare`,
    {
      method: 'POST',
      headers: checkpointHeaders(
        { 'Content-Type': 'application/json', ...workspaceGenerationHeaders() },
        options.expectedProjectId,
      ),
      body: JSON.stringify({
        ...(options.pathMapping ? { path_mapping: options.pathMapping } : {}),
        ...(options.expectedGeneration !== undefined ? { expected_generation: options.expectedGeneration } : {}),
        ...(options.expectedProjectId ? { expected_project_id: options.expectedProjectId } : {}),
        ...(options.protectionToken ? { protection_token: options.protectionToken } : {}),
      }),
    },
  );
  if (!response.ok) throw await parseError(response, 'Prepare checkpoint restore failed');
  return response.json();
}

export async function releaseProtectionToken(
  protectionToken: string | null | undefined,
  expectedProjectId?: string | null,
): Promise<void> {
  if (!protectionToken) return;
  try {
    await fetchApiResponse(`${API_BASE}/checkpoints/release-protection`, {
      method: 'POST',
      headers: checkpointHeaders({ 'Content-Type': 'application/json' }, expectedProjectId),
      body: JSON.stringify({
        protection_token: protectionToken,
        ...(expectedProjectId ? { project_id: expectedProjectId } : {}),
      }),
    });
  } catch {
    /* best-effort token release */
  }
}

export async function getWorkspaceRevision(): Promise<Record<string, unknown>> {
  const response = await fetchApiResponse(`${API_BASE}/workspace/revision`, {
    method: 'GET',
    headers: checkpointHeaders(),
  });
  if (!response.ok) throw await parseError(response, 'Workspace revision failed');
  return response.json();
}

export async function getWorkspaceHydration(): Promise<CheckpointHydrationPayload> {
  const response = await fetchApiResponse(`${API_BASE}/workspace/hydration`, {
    method: 'GET',
    headers: checkpointHeaders(),
  });
  if (!response.ok) throw await parseError(response, 'Workspace hydration failed');
  return response.json();
}

export async function createCheckpoint(
  name?: string,
  options: {
    description?: string;
    kind?: 'manual' | 'automatic';
    reason?: string;
    deduplicate?: boolean;
    protectCheckpointId?: string;
    expectedProjectId?: string | null;
    thumbnailDataUrl?: string | null;
    autoThumbnail?: boolean;
    waitForPending?: boolean;
    timeoutMs?: number;
    idempotencyKey?: string;
  } = {},
): Promise<CheckpointCreateResult> {
  const captured = await collectCheckpointState({
    waitForPending: options.waitForPending ?? true,
    timeoutMs: options.timeoutMs ?? 60_000,
  });
  const thumb =
    options.thumbnailDataUrl !== undefined
      ? options.thumbnailDataUrl
      : (options.autoThumbnail !== false ? captureWorkspaceThumbnail() : null);

  return underReference(async () => {
    const response = await fetchApiResponse(`${API_BASE}/checkpoints`, {
      method: 'POST',
      headers: checkpointHeaders(
        {
          'Content-Type': 'application/json',
          ...referenceHeaders(captured.reference_claim),
          ...workspaceGenerationHeaders(),
        },
        options.expectedProjectId,
      ),
      body: JSON.stringify({
        name: name ?? null,
        description: options.description ?? null,
        kind: options.kind ?? 'manual',
        ...(options.reason ? { reason: options.reason } : {}),
        ...(options.deduplicate ? { deduplicate: true } : {}),
        ...(options.protectCheckpointId ? { protect_checkpoint_id: options.protectCheckpointId } : {}),
        ...(options.expectedProjectId ? { expected_project_id: options.expectedProjectId } : {}),
        ...(thumb ? { thumbnail_data_url: thumb } : {}),
        chrom: captured.viewport.chrom,
        start: captured.viewport.start,
        end: captured.viewport.end,
        frontend_state: captured.frontend_state,
        panel_read_scopes: captured.panel_read_scopes,
        reference_claim: captured.reference_claim,
        expected_generation: captured.workspace_generation ?? getWorkspaceGeneration(),
        ...(options.idempotencyKey ? { idempotency_key: options.idempotencyKey } : {}),
      }),
    });
    if (!response.ok) throw await parseError(response, 'Create checkpoint failed');
    const data = (await response.json()) as CheckpointCreateResult;
    if (typeof data.workspace_generation === 'number') observeWorkspaceGeneration(data.workspace_generation);
    return data;
  });
}

export async function restoreCheckpoint(
  checkpointId: string,
  options: {
    pathMapping?: Record<string, string>;
    expectedGeneration?: number;
    expectedProjectId?: string | null;
    prepareId?: string;
    protectionToken?: string | null;
    idempotencyKey?: string;
    verifyDisplayedReads?: boolean;
    settleTimeoutMs?: number;
  } = {},
): Promise<CheckpointRestoreResult> {
  const response = await fetchApiResponse(
    `${API_BASE}/checkpoints/${encodeURIComponent(checkpointId)}/restore`,
    {
      method: 'POST',
      headers: checkpointHeaders(
        { 'Content-Type': 'application/json', ...workspaceGenerationHeaders() },
        options.expectedProjectId,
      ),
      body: JSON.stringify({
        ...(options.pathMapping ? { path_mapping: options.pathMapping } : {}),
        ...(options.expectedGeneration !== undefined ? { expected_generation: options.expectedGeneration } : {}),
        ...(options.expectedProjectId ? { expected_project_id: options.expectedProjectId } : {}),
        ...(options.prepareId ? { prepare_id: options.prepareId } : {}),
        ...(options.protectionToken ? { protection_token: options.protectionToken } : {}),
        ...(options.idempotencyKey ? { idempotency_key: options.idempotencyKey } : {}),
      }),
    },
  );
  if (!response.ok) throw await parseError(response, 'Restore checkpoint failed');
  const payload = (await response.json()) as CheckpointHydrationPayload;
  const targetGen = typeof payload.workspace_generation === 'number' ? payload.workspace_generation : null;
  const outcome = await runCoordinatedHydration(targetGen, async () => payload, {
    verifyDisplayedReads: options.verifyDisplayedReads ?? true,
    settleTimeoutMs: options.settleTimeoutMs ?? 45_000,
  });
  const { verification } = outcome;
  const obsNow = getObservedWorkspaceGeneration();
  if (outcome.skippedStale || (targetGen !== null && typeof obsNow === 'number' && targetGen < obsNow)) {
    return {
      success: false,
      stale: true,
      checkpoint: payload.checkpoint as CheckpointRecord,
      workspace_generation: Number(payload.workspace_generation ?? getWorkspaceGeneration() ?? 1),
      verification,
      payload,
    };
  }
  if (payload.op_id) {
    void acknowledgeHydrationOnce(
      () => acknowledgeBrowserRestore({
        op_id: payload.op_id,
        workspace_generation: payload.workspace_generation,
        verification,
      }),
      { opId: payload.op_id, workspaceGeneration: payload.workspace_generation },
    );
  }
  return {
    success: true,
    checkpoint: payload.checkpoint as CheckpointRecord,
    workspace_generation: Number(payload.workspace_generation ?? getWorkspaceGeneration() ?? 1),
    verification,
    payload,
  };
}

export async function branchCheckpoint(
  checkpointId: string,
  options: {
    name?: string;
    description?: string;
    pathMapping?: Record<string, string>;
    expectedGeneration?: number;
    expectedProjectId?: string | null;
    protectionToken?: string | null;
    idempotencyKey?: string;
    verifyDisplayedReads?: boolean;
    settleTimeoutMs?: number;
  } = {},
): Promise<CheckpointRestoreResult> {
  const response = await fetchApiResponse(
    `${API_BASE}/checkpoints/${encodeURIComponent(checkpointId)}/branch`,
    {
      method: 'POST',
      headers: checkpointHeaders(
        { 'Content-Type': 'application/json', ...workspaceGenerationHeaders() },
        options.expectedProjectId,
      ),
      body: JSON.stringify({
        ...(options.name ? { name: options.name } : {}),
        ...(options.description ? { description: options.description } : {}),
        ...(options.pathMapping ? { path_mapping: options.pathMapping } : {}),
        ...(options.expectedGeneration !== undefined ? { expected_generation: options.expectedGeneration } : {}),
        ...(options.expectedProjectId ? { expected_project_id: options.expectedProjectId } : {}),
        ...(options.protectionToken ? { protection_token: options.protectionToken } : {}),
        ...(options.idempotencyKey ? { idempotency_key: options.idempotencyKey } : {}),
      }),
    },
  );
  if (!response.ok) throw await parseError(response, 'Branch checkpoint failed');
  const payload = (await response.json()) as CheckpointHydrationPayload;
  const targetGen = typeof payload.workspace_generation === 'number' ? payload.workspace_generation : null;
  const outcome = await runCoordinatedHydration(targetGen, async () => payload, {
    verifyDisplayedReads: options.verifyDisplayedReads ?? true,
    settleTimeoutMs: options.settleTimeoutMs ?? 45_000,
  });
  const { verification } = outcome;
  const obsNow = getObservedWorkspaceGeneration();
  if (outcome.skippedStale || (targetGen !== null && typeof obsNow === 'number' && targetGen < obsNow)) {
    return {
      success: false,
      stale: true,
      checkpoint: payload.checkpoint as CheckpointRecord,
      workspace_generation: Number(payload.workspace_generation ?? getWorkspaceGeneration() ?? 1),
      verification,
      payload,
    };
  }
  if (payload.op_id) {
    void acknowledgeHydrationOnce(
      () => acknowledgeBrowserRestore({
        op_id: payload.op_id,
        workspace_generation: payload.workspace_generation,
        verification,
      }),
      { opId: payload.op_id, workspaceGeneration: payload.workspace_generation },
    );
  }
  return {
    success: true,
    checkpoint: payload.checkpoint as CheckpointRecord,
    workspace_generation: Number(payload.workspace_generation ?? getWorkspaceGeneration() ?? 1),
    verification,
    payload,
  };
}

export async function saveRecoverySnapshot(options: {
  autoThumbnail?: boolean;
  expectedProjectId?: string | null;
  expectedDigest?: string | null;
  expectedUpdatedAt?: string | null;
  expectedAbsent?: boolean;
} = {}): Promise<{ success: boolean; skipped?: boolean; reason?: string; project_id?: string; recovery?: CheckpointRecoveryRecord }> {
  const captured = await collectCheckpointState({ waitForPending: false, timeoutMs: 10_000 });
  // Never overwrite durable recovery with unsettled visible panel scopes (displayed_ids: null);
  // keep the previous verified recovery snapshot intact until visible panels settle (R10-H09).
  if (captured.unsettled_panels && captured.unsettled_panels.length > 0) {
    return { success: false, skipped: true, reason: 'unsettled_panels' };
  }
  const thumb = options.autoThumbnail !== false ? captureWorkspaceThumbnail() : null;
  return underReference(async () => {
    const response = await fetchApiResponse(`${API_BASE}/checkpoints/recovery`, {
      method: 'POST',
      headers: checkpointHeaders(
        {
          'Content-Type': 'application/json',
          ...referenceHeaders(captured.reference_claim),
          ...workspaceGenerationHeaders(),
        },
        options.expectedProjectId,
      ),
      body: JSON.stringify({
        chrom: captured.viewport.chrom,
        start: captured.viewport.start,
        end: captured.viewport.end,
        frontend_state: captured.frontend_state,
        panel_read_scopes: captured.panel_read_scopes,
        reference_claim: captured.reference_claim,
        ...(options.expectedProjectId ? { expected_project_id: options.expectedProjectId } : {}),
        ...(options.expectedDigest ? { expected_digest: options.expectedDigest } : {}),
        ...(options.expectedUpdatedAt ? { expected_updated_at: options.expectedUpdatedAt } : {}),
        ...(options.expectedAbsent ? { expected_absent: true } : {}),
        ...(thumb ? { thumbnail_data_url: thumb } : {}),
        expected_generation: captured.workspace_generation ?? getWorkspaceGeneration(),
      }),
    });
    if (!response.ok) throw await parseError(response, 'Save recovery snapshot failed');
    return response.json();
  });
}

export async function getRecoveryStatus(): Promise<CheckpointRecoveryStatus> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/recovery`, {
    method: 'GET',
    headers: checkpointHeaders(),
  });
  if (!response.ok) throw await parseError(response, 'Get recovery status failed');
  return response.json();
}

export async function restoreRecoverySnapshot(options: {
  projectId?: string;
  expectedProjectId?: string | null;
  pathMapping?: Record<string, string>;
  expectedGeneration?: number;
  expectedDigest?: string | null;
  expectedUpdatedAt?: string | null;
  protectionToken?: string | null;
  requireEmptyWorkspace?: boolean;
  verifyDisplayedReads?: boolean;
  settleTimeoutMs?: number;
} = {}): Promise<{
  success: boolean;
  stale?: boolean;
  project_id: string;
  workspace_generation: number;
  verification: CheckpointVerificationReport;
  payload: CheckpointHydrationPayload;
}> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/recovery/restore`, {
    method: 'POST',
    headers: checkpointHeaders(
      { 'Content-Type': 'application/json', ...workspaceGenerationHeaders() },
      options.expectedProjectId,
    ),
    body: JSON.stringify({
      ...(options.projectId ? { project_id: options.projectId } : {}),
      ...(options.expectedProjectId ? { expected_project_id: options.expectedProjectId } : {}),
      ...(options.pathMapping ? { path_mapping: options.pathMapping } : {}),
      ...(options.expectedGeneration !== undefined ? { expected_generation: options.expectedGeneration } : {}),
      ...(options.expectedDigest ? { expected_digest: options.expectedDigest } : {}),
      ...(options.expectedUpdatedAt ? { expected_updated_at: options.expectedUpdatedAt } : {}),
      ...(options.protectionToken ? { protection_token: options.protectionToken } : {}),
      ...(options.requireEmptyWorkspace ? { require_empty_workspace: true } : {}),
    }),
  });
  if (!response.ok) throw await parseError(response, 'Restore recovery snapshot failed');
  const payload = (await response.json()) as CheckpointHydrationPayload;
  const targetGen = typeof payload.workspace_generation === 'number' ? payload.workspace_generation : null;
  const outcome = await runCoordinatedHydration(targetGen, async () => payload, {
    verifyDisplayedReads: options.verifyDisplayedReads ?? true,
    settleTimeoutMs: options.settleTimeoutMs ?? 45_000,
  });
  const { verification } = outcome;
  const obsNow = getObservedWorkspaceGeneration();
  if (outcome.skippedStale || (targetGen !== null && typeof obsNow === 'number' && targetGen < obsNow)) {
    return {
      success: false,
      stale: true,
      project_id: String(payload.project_id ?? ''),
      workspace_generation: Number(payload.workspace_generation ?? getWorkspaceGeneration() ?? 1),
      verification,
      payload,
    };
  }
  if (payload.op_id) {
    void acknowledgeHydrationOnce(
      () => acknowledgeBrowserRestore({
        op_id: payload.op_id,
        workspace_generation: payload.workspace_generation,
        verification,
      }),
      { opId: payload.op_id, workspaceGeneration: payload.workspace_generation },
    );
  }
  return {
    success: true,
    project_id: String(payload.project_id ?? ''),
    workspace_generation: Number(payload.workspace_generation ?? getWorkspaceGeneration() ?? 1),
    verification,
    payload,
  };
}

export async function clearRecoverySnapshot(
  projectId?: string,
  options: { expectedDigest?: string | null; expectedUpdatedAt?: string | null } = {},
): Promise<{ success: boolean; cleared?: boolean; stale_mismatch?: boolean }> {
  const params = new URLSearchParams();
  if (projectId) params.set('project_id', projectId);
  if (options.expectedDigest) params.set('expected_digest', options.expectedDigest);
  if (options.expectedUpdatedAt) params.set('expected_updated_at', options.expectedUpdatedAt);
  const qs = params.toString() ? `?${params.toString()}` : '';
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/recovery${qs}`, {
    method: 'DELETE',
    headers: checkpointHeaders(),
  });
  if (!response.ok) throw await parseError(response, 'Clear recovery snapshot failed');
  return response.json();
}

export async function listCheckpointProjects(): Promise<{
  success: boolean;
  current_project_id: string | null;
  projects: CheckpointProjectInfo[];
}> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/projects`, {
    method: 'GET',
    headers: checkpointHeaders(),
  });
  if (!response.ok) throw await parseError(response, 'List checkpoint projects failed');
  return response.json();
}

export async function openCheckpointProject(projectId: string): Promise<CheckpointListResponse> {
  const response = await fetchApiResponse(
    `${API_BASE}/checkpoints/projects/${encodeURIComponent(projectId)}/open`,
    { method: 'POST', headers: checkpointHeaders() },
  );
  if (!response.ok) throw await parseError(response, 'Open checkpoint project failed');
  const data = (await response.json()) as CheckpointListResponse;
  if (typeof data.workspace_generation === 'number') observeWorkspaceGeneration(data.workspace_generation);
  return data;
}

async function parseAckResponse(
  response: Response,
  options: { requireMatched: boolean },
): Promise<BrowserAckResult> {
  let body: Record<string, unknown> | null = null;
  try {
    const parsed: unknown = await response.json();
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      body = parsed as Record<string, unknown>;
    }
  } catch {
    body = null;
  }
  if (body && (body.stale === true || body.code === 'workspace_replaced')) {
    return { accepted: false, stale: true, error: String(body.code ?? 'workspace_replaced') };
  }
  if (response.ok) {
    // Require EXPLICIT affirmative confirmation (R5-10): malformed JSON, HTML, or `{}`
    // without `success: true` (and `matched: true` for restore_ack) is NEVER cached as delivered!
    if (!body) {
      return { accepted: false, stale: false, error: 'Malformed acknowledgement response' };
    }
    const accepted = body.success === true && (!options.requireMatched || body.matched === true);
    return accepted
      ? { accepted: true }
      : { accepted: false, stale: false, error: String(body.error ?? body.message ?? 'Acknowledgement not confirmed') };
  }
  if (response.status >= 500) {
    throw new Error(String(body?.error ?? body?.message ?? `Acknowledgement failed: HTTP ${response.status}`));
  }
  return {
    accepted: false,
    stale: false,
    error: String(body?.error ?? body?.message ?? `HTTP ${response.status}`),
  };
}

export async function acknowledgeBrowserCapture(body: {
  op_id: string;
  workspace_generation?: number | null;
  viewport?: { chrom: string; start: number; end: number };
  frontend_state?: Record<string, unknown>;
  panel_read_scopes?: Record<string, unknown>;
  reference_claim?: ServerReference | null;
  window_id?: string;
  error?: unknown;
}): Promise<BrowserAckResult> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/browser/capture_ack`, {
    method: 'POST',
    headers: checkpointHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  return parseAckResponse(response, { requireMatched: false });
}

export async function acknowledgeBrowserRestore(body: {
  op_id?: string;
  workspace_generation?: number;
  verification?: CheckpointVerificationReport;
  error?: string;
}): Promise<BrowserAckResult> {
  const response = await fetchApiResponse(`${API_BASE}/checkpoints/browser/restore_ack`, {
    method: 'POST',
    headers: checkpointHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(body),
  });
  return parseAckResponse(response, { requireMatched: true });
}
