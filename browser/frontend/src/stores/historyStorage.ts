import type { SerializedState } from './historySlice';
import { isLabServerPage, labMember } from '../utils/labServer';
import { deploymentScope } from '../utils/rootPath';
import { sandboxId } from '../utils/sandbox';

const DB_NAME = 'fiberhmm_history';
const DB_VERSION = 1;
const STORE_NAME = 'autosave';
const LEGACY_KEY = 'latest';

function autosaveStorageKey(): string | null {
  const dep = deploymentScope();
  const depPrefix = dep ? `${dep}:` : '';
  let wsSuffix = '';
  const captured = sandboxId();
  if (captured) {
    wsSuffix = `:ws:${captured}`;
  } else if (typeof window !== 'undefined') {
    try {
      const params = new URLSearchParams(window.location.search);
      const ws = params.get('workspace')?.trim();
      if (ws) wsSuffix = `:ws:${ws}`;
    } catch { /* ignore */ }
  }
  if (isLabServerPage()) {
    const member = labMember();
    if (!member) return null; // Anonymous lab visitors must never read/write member autosaves.
    return `${depPrefix}lab:${encodeURIComponent(member)}${wsSuffix || ':main'}`;
  }
  const baseKey = wsSuffix ? `latest${wsSuffix}` : LEGACY_KEY;
  return depPrefix ? `${depPrefix}${baseKey}` : baseKey;
}

interface AutoSaveEntry {
  state: SerializedState;
  timestamp: number;
  /** The page had undoable actions (the user did something) when saved. */
  acted?: boolean;
  /** The server run it was saved under (GET /api/session/launch): an earlier
   * run's save is offered as "Reopen last session" (on the welcome card) after a normal quit. */
  bootId?: string | null;
  /** Authenticated lab member owning this entry (enforced on load in lab mode). */
  labUser?: string | null;
  /** Durable checkpoint project metadata for restart/crash recovery linkage. */
  projectId?: string | null;
  activeCheckpointId?: string | null;
  workspaceGeneration?: number | null;
}

export type { AutoSaveEntry };

function openDB(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        db.createObjectStore(STORE_NAME);
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function saveAutoSave(
  state: SerializedState,
  acted = false,
  bootId: string | null = null,
  required = false,
  meta?: { projectId?: string | null; activeCheckpointId?: string | null; workspaceGeneration?: number | null },
): Promise<void> {
  const key = autosaveStorageKey();
  if (!key) return;
  const member = isLabServerPage() ? labMember() : null;
  try {
    const db = await openDB();
    const tx = db.transaction(STORE_NAME, 'readwrite');
    const store = tx.objectStore(STORE_NAME);
    const entry: AutoSaveEntry = {
      state,
      timestamp: Date.now(),
      acted,
      ...(bootId ? { bootId } : {}),
      ...(member ? { labUser: member } : {}),
      ...(meta?.projectId ? { projectId: meta.projectId } : {}),
      ...(meta?.activeCheckpointId ? { activeCheckpointId: meta.activeCheckpointId } : {}),
      ...(typeof meta?.workspaceGeneration === 'number' ? { workspaceGeneration: meta.workspaceGeneration } : {}),
    };
    store.put(entry, key);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error ?? new Error('Session save was aborted'));
    });
    db.close();
  } catch (error) {
    if (required) throw error;
    // Silently fail — IndexedDB may be unavailable
  }
}

export async function loadAutoSave(): Promise<AutoSaveEntry | null> {
  const key = autosaveStorageKey();
  if (!key) return null;
  const inLab = isLabServerPage();
  const member = inLab ? labMember() : null;
  try {
    const db = await openDB();
    const tx = db.transaction(STORE_NAME, 'readonly');
    const store = tx.objectStore(STORE_NAME);
    const req = store.get(key);
    const result = await new Promise<AutoSaveEntry | null>((resolve, reject) => {
      req.onsuccess = () => resolve(req.result ?? null);
      req.onerror = () => reject(req.error);
    });
    db.close();
    if (!result) return null;
    // In lab mode, refuse unowned or mismatched-member autosaves.
    if (inLab && (!member || result.labUser !== member)) {
      return null;
    }
    return result;
  } catch {
    return null;
  }
}

export async function clearAutoSave(expectedTimestamp?: number): Promise<void> {
  const key = autosaveStorageKey();
  if (!key) return;
  try {
    const db = await openDB();
    const tx = db.transaction(STORE_NAME, 'readwrite');
    const store = tx.objectStore(STORE_NAME);
    if (typeof expectedTimestamp === 'number' && Number.isFinite(expectedTimestamp)) {
      const getReq = store.get(key);
      await new Promise<void>((resolve, reject) => {
        getReq.onsuccess = () => {
          const existing = getReq.result as AutoSaveEntry | undefined;
          if (!existing || existing.timestamp === expectedTimestamp) {
            store.delete(key);
          }
          resolve();
        };
        getReq.onerror = () => reject(getReq.error);
      });
    } else {
      store.delete(key);
    }
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    db.close();
  } catch {
    // Silently fail
  }
}

// A session restored from a save that had work keeps counting as work, so a
// later reload still offers it (the restore doesn't bring back undo history).
let restoredWork = false;
export function markRestoredWork(): void { restoredWork = true; }
export function hasRestoredWork(): boolean { return restoredWork; }
