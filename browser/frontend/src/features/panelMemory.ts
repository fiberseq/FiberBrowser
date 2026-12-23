/**
 * What an analysis panel showed, kept after it closes (audit VAR-7 / bug 3): closing the insertion lens or Variants
 * (or the split panels around them) and opening it again shows the last insertion, its Identify result, the last
 * scan and selection, instead of "Open an insertion first". Closing a panel is not clearing its analysis: each panel
 * has a Clear for that (forgetPanelMemory).
 *
 * Kept for this page only (not in sessions: a session file carries the open panels' own state). A remembered state is
 * offered again only while the same data is open: its dataset (by id and files) and reference, as when it was kept
 * (a dataset id reused for other files, or another session's, never gets it).
 */
import { useBrowserStore } from '../stores/browserStore';
import type { PanelConfig } from '../types';

type Fields = Partial<Record<keyof PanelConfig, unknown>>;
type State = ReturnType<typeof useBrowserStore.getState>;

/** What a kept state is about: its dataset's id, files and the reference ('' when it names no open dataset). */
export function datasetIdentity(datasetId: string | undefined | null, state: Pick<State, 'datasets' | 'fastaPath'>): string {
  const d = datasetId ? state.datasets.find(x => x.id === datasetId) : undefined;
  return d ? JSON.stringify([d.id, d.paths ?? d.path ?? '', state.fastaPath ?? '']) : '';
}

interface Memory {
  /** The PanelConfig fields kept, by panel content type. */
  fields: (keyof PanelConfig)[];
  /** Whether a panel's fields are worth keeping (an insertion is open, a scan was made…). */
  worth: (panel: PanelConfig) => boolean;
  /** The data the fields are about (datasetIdentity of their dataset). */
  identity: (fields: Fields, state: State) => string;
  kept: Fields | null;
  keptIdentity: string;
}

const memories = new Map<string, Memory>();
let unsubscribe: (() => void) | null = null;

function capture(state: State): void {
  for (const [type, memory] of memories) {
    const panel = state.panels.find(p => p.contentType === type);
    if (!panel || !memory.worth(panel)) continue;
    const kept: Fields = {};
    for (const field of memory.fields) if (panel[field] !== undefined) kept[field] = panel[field];
    memory.kept = kept;
    memory.keptIdentity = memory.identity(kept, state);
  }
}

/** Keep these fields of the panel of this content type whenever they are worth it (the latest, until forgotten). */
export function rememberPanelFields(contentType: string, fields: (keyof PanelConfig)[], worth: (panel: PanelConfig) => boolean,
  identity: (fields: Fields, state: State) => string): void {
  const before = memories.get(contentType);
  memories.set(contentType, { fields, worth, identity, kept: before?.kept ?? null, keptIdentity: before?.keptIdentity ?? '' });
  if (unsubscribe) return;
  let last = useBrowserStore.getState().panels;
  capture(useBrowserStore.getState());
  unsubscribe = useBrowserStore.subscribe(s => {
    if (s.panels === last) return;
    last = s.panels;
    capture(s);
  });
}

/** The fields kept for a content type (null: nothing, or forgotten). */
export function rememberedPanelFields(contentType: string): Fields | null {
  runMoves(contentType);
  return memories.get(contentType)?.kept ?? null;
}

/**
 * Change what is kept for a content type while its panel is closed (e.g. Variants' SNP ticks following a selection
 * changed meanwhile, so the next open restores the current one). `update` returns the new fields (a new object: the
 * kept one may be the closed panel's own) or null for no change. Returns whether anything changed.
 */
export function updateRememberedPanelFields(contentType: string, update: (kept: Fields) => Fields | null): boolean {
  runMoves(contentType);
  const memory = memories.get(contentType);
  if (!memory?.kept) return false;
  const next = update(memory.kept);
  if (!next || next === memory.kept) return false;
  memory.kept = next;
  return true;
}

/** "Clear": forget what this panel showed (the next open starts empty). */
export function forgetPanelMemory(contentType: string): void {
  const memory = memories.get(contentType);
  if (memory) memory.kept = null;
}

/**
 * Memories that moved to another panel type (3.2.1: the insertion lens's to Variants, which hosts the lens): what the
 * old type kept is moved over once, the first time the new type's memory is read while `when` holds.
 */
const moves: { from: string; to: string; when: () => boolean }[] = [];
export function registerPanelMemoryMove(from: string, to: string, when: () => boolean = () => true): void {
  if (!moves.some(m => m.from === from && m.to === to)) moves.push({ from, to, when });
}

/**
 * Move what `from` kept to `to` (only the fields `to` keeps and has not kept itself, and only when both are about the
 * same data or `to` kept nothing); `from` then forgets it. Returns whether anything moved.
 */
export function movePanelMemory(from: string, to: string): boolean {
  const a = memories.get(from);
  const b = memories.get(to);
  if (!a?.kept || !b) return false;
  if (b.kept && b.keptIdentity && b.keptIdentity !== a.keptIdentity) return false;
  const fields = b.fields.filter(f => a.kept![f] !== undefined && b.kept?.[f] === undefined);
  if (!fields.length) return false;
  b.kept = { ...(b.kept ?? {}), ...Object.fromEntries(fields.map(f => [f, a.kept![f]])) };
  if (!b.keptIdentity) b.keptIdentity = a.keptIdentity;
  a.kept = null;
  a.keptIdentity = '';
  return true;
}

function runMoves(to: string): void {
  for (const m of moves) if (m.to === to && m.when()) movePanelMemory(m.from, to);
}

/**
 * Put the kept fields back on the open panel of this content type, when it is empty (its first field unset) and the
 * same data is open (the identity it was kept with). Returns whether it did.
 */
export function restorePanelFields(contentType: string): boolean {
  const kept = rememberedPanelFields(contentType);
  const memory = memories.get(contentType);
  const state = useBrowserStore.getState();
  if (!kept || !memory || !memory.keptIdentity || memory.identity(kept, state) !== memory.keptIdentity) return false;
  const panel = state.panels.find(p => p.contentType === contentType);
  const fields = memories.get(contentType)!.fields;
  // Only into an empty panel (its first field unset), never over what it shows; other fields only where unset.
  if (!panel || panel[fields[0]] !== undefined) return false;
  const missing = Object.fromEntries(Object.entries(kept).filter(([f]) => panel[f as keyof PanelConfig] === undefined));
  useBrowserStore.setState(s => ({ panels: s.panels.map(p => (p.id === panel.id ? { ...p, ...missing } : p)) }));
  return true;
}

/** Test helper. */
export function resetPanelMemory(): void {
  for (const memory of memories.values()) { memory.kept = null; memory.keptIdentity = ''; }
}
