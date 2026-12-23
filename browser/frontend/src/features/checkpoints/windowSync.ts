/**
 * Same-workspace multi-window checkpoint synchronization (Checkpoints Phase 2).
 *
 * Uses `BroadcastChannel` scoped strictly to the current workspace (`main` or
 * `?workspace=ws-...`) for immediate peer notification while server heartbeats
 * remain authoritative for desktop windows, different browser contexts, and Python.
 */
import { clientWindowId } from './workspaceGeneration';
import { isLabServerPage, labMember } from '../../utils/labServer';
import { deploymentScope } from '../../utils/rootPath';
import { sandboxId } from '../../utils/sandbox';

export type CheckpointSyncMessage =
  | {
      type: 'list-changed';
      workspaceScope: string;
      senderWindowId: string;
      checkpointRevision?: number;
      activeCheckpointId?: string | null;
      projectId?: string | null;
    }
  | {
      type: 'workspace-replaced';
      workspaceScope: string;
      senderWindowId: string;
      workspaceGeneration: number;
      checkpointRevision?: number;
      activeCheckpointId?: string | null;
      checkpointName?: string | null;
      previousCheckpointId?: string | null;
      previousGeneration?: number | null;
      previousProjectId?: string | null;
    };

type SyncListener = (msg: CheckpointSyncMessage) => void;

const listeners = new Set<SyncListener>();
let channel: BroadcastChannel | null = null;
let channelScope: string | null = null;

export function currentWorkspaceScope(): string {
  const dep = deploymentScope();
  const depPrefix = dep ? `${dep}:` : '';
  let base = 'main';
  const captured = sandboxId();
  if (captured) {
    base = captured.startsWith('ws-') ? `ws:${captured}` : `sb:${captured}`;
  } else if (typeof window !== 'undefined') {
    try {
      const params = new URLSearchParams(window.location.search);
      const ws = params.get('workspace');
      if (ws && ws.trim()) base = `ws:${ws.trim()}`;
      else {
        const sb = params.get('sandbox');
        if (sb && sb.trim()) base = `sb:${sb.trim()}`;
      }
    } catch { /* ignore */ }
  }
  if (isLabServerPage()) {
    const member = labMember();
    if (!member) return `${depPrefix}lab:anon:${base}`;
    return `${depPrefix}lab:${encodeURIComponent(member)}:${base}`;
  }
  return `${depPrefix}${base}`;
}

function ensureChannel(): BroadcastChannel | null {
  if (typeof BroadcastChannel === 'undefined') return null;
  if (isLabServerPage() && !labMember()) return null;
  const scope = currentWorkspaceScope();
  if (channel && channelScope === scope) return channel;
  if (channel) {
    try { channel.close(); } catch { /* ignore */ }
  }
  try {
    channel = new BroadcastChannel(`fiberbrowser:ckpt:sync:${scope}`);
    channelScope = scope;
    channel.onmessage = (event: MessageEvent) => {
      const msg = event.data as CheckpointSyncMessage | undefined;
      if (!msg || typeof msg !== 'object') return;
      if (msg.workspaceScope !== scope) return;
      if (msg.senderWindowId === clientWindowId()) return;
      for (const listener of listeners) {
        try {
          listener(msg);
        } catch (err) {
          console.error('Checkpoint window sync listener failed:', err);
        }
      }
    };
    return channel;
  } catch {
    channel = null;
    channelScope = null;
    return null;
  }
}

export function broadcastCheckpointListChanged(details: {
  checkpointRevision?: number;
  activeCheckpointId?: string | null;
  projectId?: string | null;
} = {}): void {
  const ch = ensureChannel();
  if (!ch) return;
  const msg: CheckpointSyncMessage = {
    type: 'list-changed',
    workspaceScope: currentWorkspaceScope(),
    senderWindowId: clientWindowId(),
    ...details,
  };
  try { ch.postMessage(msg); } catch { /* ignore */ }
}

export function broadcastWorkspaceReplaced(details: {
  workspaceGeneration: number;
  checkpointRevision?: number;
  activeCheckpointId?: string | null;
  checkpointName?: string | null;
  previousCheckpointId?: string | null;
  previousGeneration?: number | null;
  previousProjectId?: string | null;
}): void {
  const ch = ensureChannel();
  if (!ch) return;
  const msg: CheckpointSyncMessage = {
    type: 'workspace-replaced',
    workspaceScope: currentWorkspaceScope(),
    senderWindowId: clientWindowId(),
    ...details,
  };
  try { ch.postMessage(msg); } catch { /* ignore */ }
}

export function onCheckpointSyncMessage(listener: SyncListener): () => void {
  ensureChannel();
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function closeCheckpointSyncChannelForTests(): void {
  listeners.clear();
  if (channel) {
    try { channel.close(); } catch { /* ignore */ }
    channel = null;
    channelScope = null;
  }
}
