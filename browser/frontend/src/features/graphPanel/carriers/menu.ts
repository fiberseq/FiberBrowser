/**
 * The insertion menu's carrier items (3.2 graph-panel interactions): Quantify this insertion…, and a Carriers
 * submenu (select carriers / non-carriers, add carriers, keep only carriers / non-carriers, clear, split by carrier).
 * GraphPanel adds the entries under the selection's Inspect / Expand / Focus and hands `gc:` actions here.
 */
import { create } from 'zustand';
import { useBrowserStore } from '../../../stores/browserStore';
import type { GraphSelection } from '../inspection';
import { featureLabel, featureRefFromSelection, type CarrierAction } from './actions';
import { routeGraphQuant } from './quantRoute';

type Item = { kind: 'item'; action: string; icon: string; label: string; title?: string };
type Entry = Item | { kind: 'submenu'; id: string; icon: string; label: string; entries: Item[] };

export function carrierMenuEntries(sel: GraphSelection | null | undefined): Entry[] {
  if (!featureRefFromSelection(sel)) return [];
  return [
    { kind: 'item', action: 'gc:quantify', icon: 'stats', label: 'Quantify this insertion…',
      title: 'Carriers vs non-carriers per dataset: openings, accessibility, nucleosomes in the inserted sequence (non-carriers at the junction)' },
    { kind: 'submenu', id: 'carriers', icon: 'eye', label: 'Carriers', entries: [
      { kind: 'item', action: 'gc:select', icon: 'eye', label: 'Select carriers', title: 'In every panel of each dataset (the graph and its pop-outs too)' },
      { kind: 'item', action: 'gc:add', icon: 'eye', label: 'Add carriers to the selection' },
      { kind: 'item', action: 'gc:select-non', icon: 'eye', label: 'Select non-carriers' },
      { kind: 'item', action: 'gc:filter', icon: 'filter', label: 'Keep only carriers' },
      { kind: 'item', action: 'gc:filter-non', icon: 'filter', label: 'Keep only non-carriers' },
      { kind: 'item', action: 'gc:clear', icon: 'eye-off', label: 'Clear the carrier filter' },
      { kind: 'item', action: 'gc:split', icon: 'split', label: 'Split by carrier', title: 'Peer panels per dataset: carriers and non-carriers, with the same tools and linking' },
    ] },
  ];
}

/** Open the Quantify card on an insertion of a graph panel. */
export function openGraphQuantFor(sel: GraphSelection, panelId: string): void {
  const ref = featureRefFromSelection(sel);
  if (!ref) return;
  const open = { panelId, ref, label: featureLabel(ref) };
  useBrowserStore.getState().openGraphQuant(open);
  // 3.2.1: Variants › Compare docked on it (the classic layout keeps the floating card).
  routeGraphQuant(open, sel);
}

/** What a carrier action found (e.g. "No non-carriers are present…"): a plain notice, never an error. */
export const useCarrierNotice = create<{ text: string | null; set: (text: string | null) => void }>(set => ({
  text: null, set: text => set({ text }),
}));

/** Run a menu action: its outcome is a notice; only a failed request is an error (`onError`). */
export function handleCarrierMenu(action: string, sel: GraphSelection, panelId: string, onError?: (m: string | null) => void): void {
  useCarrierNotice.getState().set(null);
  if (action === 'gc:quantify') { openGraphQuantFor(sel, panelId); return; }
  const ref = featureRefFromSelection(sel);
  if (!ref) return;
  import('../../variants/genotypeActions').then(m => m.graphCarrierAction(action.slice(3) as CarrierAction, ref)).then(m => useCarrierNotice.getState().set(m), e => onError?.(e?.message ?? String(e)));
}
