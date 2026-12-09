/**
 * Min footprints' automatic relax, across every read panel in view (3.1.3). Min footprints is one value for the whole
 * view, so it relaxes only when every dataset panel with reads in view would otherwise be empty:
 * - to 0 ("every called read") when the untouched default (5) hid every read of every such panel, some for having
 *   fewer footprint calls (short reads, amplicons);
 * - to "All reads, including uncalled" when no read of any such panel has footprint calls (uncalled files: raw
 *   evidence), from the untouched default or its own relax to 0.
 * In a mixed view (a panel shows reads) nothing changes: the emptied panel keeps its card and its button, so the other
 * datasets' hidden reads never come back into their display and analyses. Per-dataset Min footprints is the 3.2
 * follow-up.
 */
import { useBrowserStore } from '../stores/browserStore';

/** A read panel's state for the relax: loading; reads shown; emptied by Min footprints (fewer calls, or all
 *  uncalled; with how many it hid); or no reads in view at all (does not count). */
export type PanelReadState =
  | { kind: 'pending' }
  | { kind: 'shown' }
  | { kind: 'none' }
  | { kind: 'few' | 'uncalled'; hidden: number; datasetId: string; label: string };

export const AUTO_RELAX_MIN_HIDDEN = 10;

/** What the relax does for these panel states: nothing, relax to 0, or to All reads (with the panel it names). */
export function autoRelaxDecision(states: PanelReadState[]): { to: 'zero' | 'all'; datasetId: string; label: string; hidden: number } | null {
  if (!states.length || states.some(s => s.kind === 'pending' || s.kind === 'shown')) return null;
  const emptied = states.filter((s): s is Extract<PanelReadState, { hidden: number }> => s.kind === 'few' || s.kind === 'uncalled');
  if (!emptied.length) return null;
  const pick = (kind: 'few' | 'uncalled') => emptied.filter(s => s.kind === kind).sort((a, b) => b.hidden - a.hidden)[0];
  const few = pick('few');
  if (few) return few.hidden >= AUTO_RELAX_MIN_HIDDEN ? { to: 'zero', datasetId: few.datasetId, label: few.label, hidden: few.hidden } : null;
  const uncalled = pick('uncalled')!;
  return uncalled.hidden >= AUTO_RELAX_MIN_HIDDEN ? { to: 'all', datasetId: uncalled.datasetId, label: uncalled.label, hidden: uncalled.hidden } : null;
}

const states = new Map<string, PanelReadState>();
let scheduled = false;

function decide(): void {
  scheduled = false;
  const d = autoRelaxDecision([...states.values()]);
  if (!d) return;
  const notice = { datasetId: d.datasetId, label: d.label, hidden: d.hidden };
  const st = useBrowserStore.getState();
  if (d.to === 'zero') st.relaxDefaultMinFootprints(notice);
  else st.relaxToAllReadsMinFootprints(notice);
}

/** A read panel reports its state (by its panel key); the relax decides once the reports settle. */
export function reportPanelReadState(panelKey: string, state: PanelReadState): void {
  states.set(panelKey, state);
  if (!scheduled) { scheduled = true; queueMicrotask(decide); }
}

/** The panel left the view: it no longer counts. */
export function clearPanelReadState(panelKey: string): void {
  states.delete(panelKey);
  if (!scheduled) { scheduled = true; queueMicrotask(decide); }
}

/** Tests: forget every panel. */
export function resetPanelReadStates(): void { states.clear(); scheduled = false; }
