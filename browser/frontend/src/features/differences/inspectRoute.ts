/**
 * Where an explicit "inspect" goes (3.2.1 Variants, V4). Every entry that inspects a difference or a graph selection
 * (⌘/Ctrl-click or right-click › Inspect on a difference or an SV, the graph's Inspect, Variants rows, hub hit links)
 * ends in `useDifferenceSelection.select` or `selectGraph(sel, true)`; those call `routeInspect`, and the Variants
 * feature (register.tsx) routes it: Variants opens docked at Inspect › Evidence or Graph with the variant as its focus.
 *
 * Only explicit selections route: restoring a session or an undo snapshot writes the stores directly and never opens
 * a panel. With no router (classic layout, component tests) nothing happens and the floating host shows it.
 */
import type { DifferenceSelection } from './selectionStore';
import type { GraphSelection } from '../graphPanel/inspection';

export type InspectRequest = { kind: 'difference'; selection: DifferenceSelection } | { kind: 'graph'; selection: GraphSelection };

let router: ((request: InspectRequest) => void) | null = null;

export function setInspectRouter(fn: ((request: InspectRequest) => void) | null): void {
  router = fn;
}

export function routeInspect(request: InspectRequest): void {
  try { router?.(request); } catch (err) { console.warn('Inspect routing failed', err); }
}
