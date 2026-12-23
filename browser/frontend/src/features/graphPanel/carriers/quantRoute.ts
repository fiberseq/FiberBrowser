/**
 * Where an opened graph Quantify goes (3.2.1 Variants, V6). "Quantify this insertion…" (the graph's insertion menu),
 * the graph inspector's Quantify and the notebook's set_graph_quant(open=True) set `graphQuant.open`, then call
 * `routeGraphQuant`; the Variants feature (register.tsx) routes it: Variants opens docked at Compare on that insertion.
 * Restoring a session or an undo snapshot writes the store directly and never opens a panel. With no router (the
 * classic layout, component tests) nothing happens and the floating card shows it, as in 3.2.0.
 */
import type { GraphSelection } from '../inspection';
import type { GraphQuantOpen } from './store';

let router: ((open: GraphQuantOpen, selection?: GraphSelection) => void) | null = null;

export function setGraphQuantRouter(fn: ((open: GraphQuantOpen, selection?: GraphSelection) => void) | null): void {
  router = fn;
}

export function routeGraphQuant(open: GraphQuantOpen, selection?: GraphSelection): void {
  try { router?.(open, selection); } catch (err) { console.warn('Graph Quantify routing failed', err); }
}
