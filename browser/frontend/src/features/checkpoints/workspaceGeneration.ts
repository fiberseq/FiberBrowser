/**
 * Client-side workspace generation tracking & cross-window replacement coordination.
 *
 * Every full workspace replacement on the server (checkpoint restore or session import)
 * increments `workspaceGeneration`. Stale background pushes (live figure state, settings
 * writes) check this generation and are suppressed during active checkpoint hydration.
 */

export const WORKSPACE_GENERATION_HEADER = 'X-FiberBrowser-Workspace-Generation';

export interface PendingCheckpointOp {
  op_id: string;
  type: 'capture' | 'hydrate';
  workspace_generation?: number | null;
  checkpoint_id?: string | null;
  target_window_id?: string | null;
}

const WINDOW_ID =
  typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? `win-${crypto.randomUUID().slice(0, 12)}`
    : `win-${Math.random().toString(36).slice(2, 14)}`;

let appliedGeneration: number | null = null;
let observedGeneration: number | null = null;
let restoringCheckpoint = 0;

type GenerationListener = (nextGen: number, prevGen: number | null) => void;
type PendingOpListener = (op: PendingCheckpointOp) => void;

const generationListeners = new Set<GenerationListener>();
const pendingOpListeners = new Set<PendingOpListener>();

export function clientWindowId(): string {
  return WINDOW_ID;
}

/** The workspace generation currently applied to this tab's store/UI. */
export function getWorkspaceGeneration(): number | null {
  return appliedGeneration;
}

/** Highest workspace generation observed from the server (may be ahead of applied while hydrating). */
export function getObservedWorkspaceGeneration(): number | null {
  return observedGeneration;
}

/** Record that this tab has applied/committed `gen` (monotonic; rejects backward movement). */
export function setWorkspaceGeneration(gen: number | null | undefined): void {
  if (typeof gen !== 'number' || !Number.isFinite(gen) || gen < 1) return;
  const g = Math.floor(gen);
  if (appliedGeneration !== null && g < appliedGeneration) return;
  appliedGeneration = g;
  if (observedGeneration === null || g > observedGeneration) {
    observedGeneration = g;
  }
}

/**
 * Authoritatively adopt the initial workspace generation once the page has loaded its
 * initial workspace state (e.g. from `/api/status`). If a higher replacement generation
 * was already observed earlier from metadata/heartbeat polling, immediately notifies
 * generation listeners so the tab hydrates to that newer generation.
 */
export function adoptInitialWorkspaceGeneration(gen: unknown): void {
  if (typeof gen !== 'number' || !Number.isFinite(gen) || gen < 1) return;
  const g = Math.floor(gen);
  if (appliedGeneration !== null) {
    observeWorkspaceGeneration(g);
    return;
  }
  appliedGeneration = g;
  if (observedGeneration === null || g > observedGeneration) {
    observedGeneration = g;
    return;
  }
  if (observedGeneration > appliedGeneration) {
    const next = observedGeneration;
    for (const listener of generationListeners) {
      try {
        listener(next, appliedGeneration);
      } catch (err) {
        console.error('Workspace generation listener failed:', err);
      }
    }
  }
}

/**
 * Observe a server-reported workspace generation (from heartbeat, revision poll, checkpoint
 * metadata refresh, or Jupyter poll). NEVER initializes or advances `appliedGeneration` —
 * only authoritative workspace loading (`adoptInitialWorkspaceGeneration`) or completed
 * hydration (`setWorkspaceGeneration`) advances the applied generation.
 */
export function observeWorkspaceGeneration(serverGen: unknown): void {
  if (typeof serverGen !== 'number' || !Number.isFinite(serverGen) || serverGen < 1) return;
  const next = Math.floor(serverGen);
  if (observedGeneration === null || next > observedGeneration) {
    observedGeneration = next;
  }
  if (appliedGeneration !== null && next > appliedGeneration) {
    for (const listener of generationListeners) {
      try {
        listener(next, appliedGeneration);
      } catch (err) {
        console.error('Workspace generation listener failed:', err);
      }
    }
  }
}

export function observePendingCheckpointOp(op: unknown): void {
  if (!op || typeof op !== 'object') return;
  const candidate = op as Partial<PendingCheckpointOp>;
  if (typeof candidate.op_id !== 'string' || (candidate.type !== 'capture' && candidate.type !== 'hydrate')) {
    return;
  }
  const normalized: PendingCheckpointOp = {
    op_id: candidate.op_id,
    type: candidate.type,
    workspace_generation: typeof candidate.workspace_generation === 'number' ? candidate.workspace_generation : null,
    checkpoint_id: typeof candidate.checkpoint_id === 'string' ? candidate.checkpoint_id : null,
    target_window_id: typeof candidate.target_window_id === 'string' ? candidate.target_window_id : null,
  };
  for (const listener of pendingOpListeners) {
    try {
      listener(normalized);
    } catch (err) {
      console.error('Pending checkpoint op listener failed:', err);
    }
  }
}

export function onWorkspaceGenerationAdvance(listener: GenerationListener): () => void {
  generationListeners.add(listener);
  return () => { generationListeners.delete(listener); };
}

export function onPendingCheckpointOp(listener: PendingOpListener): () => void {
  pendingOpListeners.add(listener);
  return () => { pendingOpListeners.delete(listener); };
}

export function isRestoringCheckpoint(): boolean {
  return restoringCheckpoint > 0;
}

export async function duringCheckpointRestore<T>(fn: () => Promise<T>): Promise<T> {
  restoringCheckpoint += 1;
  try {
    return await fn();
  } finally {
    restoringCheckpoint = Math.max(0, restoringCheckpoint - 1);
  }
}

export function workspaceGenerationHeaders(): Record<string, string> {
  return appliedGeneration !== null
    ? { [WORKSPACE_GENERATION_HEADER]: String(appliedGeneration) }
    : {};
}

export function resetWorkspaceGenerationForTests(): void {
  appliedGeneration = null;
  observedGeneration = null;
  restoringCheckpoint = 0;
}
