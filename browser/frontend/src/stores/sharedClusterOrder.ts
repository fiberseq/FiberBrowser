/**
 * One cluster order for every open panel (pool → find → compare).
 *
 * Clusters are numbered in one label space across the panels of a run (a pooled fit gives cluster 2 the same meaning
 * in every sample), and colours and names come from that number. Their vertical order used to be kept per panel
 * (`clusterOrder[stateKey]`), and several writers set it for one panel at a time: a sort per request round or per
 * unlinked panel, a drag in one read track, a re-cluster that kept each panel's own old order, a refit that carried
 * each panel's order through its own preview match, a dynamic pass that appended new clusters per panel. Panels then
 * drew the same clusters in different orders (user report against 3.1.3).
 *
 * The rule here: within a label space, every panel's order is the shared order restricted to its clusters. A write
 * to one panel's order reorders the shared order (its clusters take the slots they hold there, mergeScopedSortOrder),
 * and every other panel follows. It is enforced in the store's `set` (sharedClusterOrderMiddleware), so every writer
 * (sorts, drags, merges, restores, undo, tree branches, Python pushes) goes through it.
 *
 * Label spaces: the panels one fit labelled (a Cluster run over several samples, its refit, merges and dynamic passes)
 * share one (clusterLabelSpace); a panel clustered on its own later has its own, and its numbers are not forced into
 * the others' order. An SV allele split's groups belong to its panel alone; named groups share an order only with the
 * panels carrying the same names.
 *
 * `clusterOrderScope: 'per-panel'` keeps the old per-panel orders (a parameter; the default is 'shared').
 */
import type { StateCreator, StoreApi } from 'zustand';
import type { BrowserState } from './browserStore';

export type ClusterOrderScope = 'shared' | 'per-panel';
export const DEFAULT_CLUSTER_ORDER_SCOPE: ClusterOrderScope = 'shared';

type OrderState = Pick<BrowserState, 'clusterOrder' | 'clusterAssignments' | 'panels'> & {
  clusterOrderScope?: ClusterOrderScope;
  clusterLabelSpace?: Record<string, string>;
  svSplits?: Record<string, unknown>;
  clusterGroupLabels?: Record<string, Record<number, string>>;
  clusterTreeNodes?: BrowserState['clusterTreeNodes'];
  activeClusterTreeNodeId?: string | null;
};

const idCache = new WeakMap<object, number[]>();
/** The clusters a panel holds (ascending). */
export function clusterIdsOf(assignments: Record<string, number> | undefined): number[] {
  if (!assignments) return [];
  let ids = idCache.get(assignments);
  if (!ids) {
    ids = [...new Set(Object.values(assignments))].sort((a, b) => a - b);
    idCache.set(assignments, ids);
  }
  return ids;
}

const stable = (labels: Record<number, string>) => JSON.stringify(Object.entries(labels).sort(([a], [b]) => Number(a) - Number(b)));

/** Panels whose fit is not recorded (sessions before 3.1.4, fixtures) share this space. */
export const DEFAULT_LABEL_SPACE = 'default';

/** The grouping key of a fit's space and its group names (named groups only share an order with the same names). */
export function labelSpaceKey(space: string | undefined, labels: Record<number, string> | null | undefined): string {
  const base = space ?? DEFAULT_LABEL_SPACE;
  return labels && Object.keys(labels).length ? `${base}|groups:${stable(labels)}` : base;
}

/**
 * The label space a panel's clusters belong to: the fit that numbered them (clusterLabelSpace: one id for every panel
 * one fit labels; a panel clustered on its own has its own), with its group names. Null: its own (an SV allele split).
 */
export function labelSpaceOf(state: OrderState, key: string): string | null {
  if (state.svSplits && key in state.svSplits) return null;
  return labelSpaceKey(state.clusterLabelSpace?.[key], state.clusterGroupLabels?.[key]);
}

/** Panels' state keys in display order, then any other keys holding clusters (ascending). */
function rankedKeys(state: OrderState): string[] {
  const out: string[] = [];
  for (const p of state.panels ?? []) {
    if (p.contentType !== 'dataset' && !p.datasetId) continue;
    const key = p.stateKey ?? p.datasetId;
    if (key && !out.includes(key)) out.push(key);
  }
  const rest = [...new Set([...Object.keys(state.clusterAssignments ?? {}), ...Object.keys(state.clusterOrder ?? {})])]
    .filter(k => !out.includes(k)).sort();
  return [...out, ...rest];
}

/**
 * `order`'s clusters take the slots they hold in `shared`, in `order`'s order; clusters new to `shared` go in after
 * the cluster that precedes them in `order` (else first).
 */
export function overlayOrder(shared: number[], order: number[]): number[] {
  const incoming = new Set(order);
  const placed = order.filter(c => shared.includes(c));
  let next = 0;
  const out = shared.map(c => (incoming.has(c) ? placed[next++] : c));
  for (let i = 0; i < order.length; i++) {
    const c = order[i];
    if (out.includes(c)) continue;
    const before = i > 0 ? out.indexOf(order[i - 1]) : -1;
    out.splice(before + 1, 0, c);
  }
  return out;
}

/**
 * One order holding as many of the given orders as it can, earlier orders first: each order's "a before b" steps are
 * kept unless an earlier order already puts b before a (Codex round 3 #1, #2: rebuilding the order by overlaying
 * partial orders could reverse a panel no one changed). Clusters no order relates keep the place they first appear.
 */
export function mergeChains(chains: number[][]): number[] {
  const rank = new Map<number, number>();
  for (const chain of chains) for (const c of chain) if (!rank.has(c)) rank.set(c, rank.size);
  const next = new Map<number, Set<number>>();
  const reaches = (from: number, to: number) => {
    const stack = [from];
    const seen = new Set<number>();
    while (stack.length) {
      const c = stack.pop()!;
      if (c === to) return true;
      if (seen.has(c)) continue;
      seen.add(c);
      for (const d of next.get(c) ?? []) stack.push(d);
    }
    return false;
  };
  for (const chain of chains) for (let i = 1; i < chain.length; i++) {
    const a = chain[i - 1], b = chain[i];
    if (a === b || next.get(a)?.has(b) || reaches(b, a)) continue;
    next.set(a, (next.get(a) ?? new Set()).add(b));
  }
  const indeg = new Map<number, number>([...rank.keys()].map(c => [c, 0]));
  for (const outs of next.values()) for (const d of outs) indeg.set(d, indeg.get(d)! + 1);
  const ready = [...rank.keys()].filter(c => indeg.get(c) === 0);
  const out: number[] = [];
  while (ready.length) {
    ready.sort((x, y) => rank.get(x)! - rank.get(y)!);
    const c = ready.shift()!;
    out.push(c);
    for (const d of next.get(c) ?? []) { indeg.set(d, indeg.get(d)! - 1); if (indeg.get(d) === 0) ready.push(d); }
  }
  return out;
}

/** The shared order of a label space: the ranked panels' orders, the first panel's winning ties. */
function mergeOrders(orders: number[][]): number[] {
  return mergeChains(orders);
}

/** The order a panel shows: the shared order, limited to its clusters (its order's and its assignments'). */
export function projectOrder(shared: number[], own: number[] | undefined, ids: number[]): number[] {
  const keep = new Set([...ids, ...(own ?? [])]);
  const out = shared.filter(c => keep.has(c));
  for (const c of ids) if (!out.includes(c)) out.push(c);
  return out;
}

/**
 * The shared order a panel joining its label space should take (setClusterAssignments' initial order): the other
 * panels' orders merged. Empty for a panel on its own, or with per-panel order.
 */
export function sharedOrderFor(state: OrderState, key: string, space: string | null = labelSpaceOf(state, key)): number[] {
  return mergeOrders(otherOrdersInSpace(state, key, space));
}

/** The other panels' orders in a label space (ranked; none for a panel on its own, or with per-panel order). */
export function otherOrdersInSpace(state: OrderState, key: string, space: string | null = labelSpaceOf(state, key)): number[][] {
  if ((state.clusterOrderScope ?? DEFAULT_CLUSTER_ORDER_SCOPE) !== 'shared' || space === null) return [];
  return rankedKeys(state)
    .filter(k => k !== key && state.clusterOrder?.[k]?.length && labelSpaceOf(state, k) === space
      && clusterIdsOf(state.clusterAssignments?.[k]).length > 0)
    .map(k => state.clusterOrder[k]);
}

/**
 * Whether one order holds every given order as its projection: the "a before b" steps of all of them have no cycle
 * (A [0,1], B [1,2], C [2,0] each agree pairwise, yet no one order draws all three).
 */
export function chainsConsistent(orders: number[][]): boolean {
  const next = new Map<number, Set<number>>();
  const indeg = new Map<number, number>();
  for (const order of orders) for (let i = 0; i < order.length; i++) {
    if (!indeg.has(order[i])) indeg.set(order[i], 0);
    if (i === 0 || order[i - 1] === order[i]) continue;
    const out = next.get(order[i - 1]) ?? new Set<number>();
    if (!out.has(order[i])) { out.add(order[i]); indeg.set(order[i], (indeg.get(order[i]) ?? 0) + 1); }
    next.set(order[i - 1], out);
  }
  const queue = [...indeg].filter(([, d]) => d === 0).map(([c]) => c);
  let seen = 0;
  while (queue.length) {
    const c = queue.pop()!;
    seen++;
    for (const d of next.get(c) ?? []) { indeg.set(d, indeg.get(d)! - 1); if (indeg.get(d) === 0) queue.push(d); }
  }
  return seen === indeg.size;
}

/**
 * Whether these panels already agree: each order holds all its panel's clusters, and one shared order holds every
 * panel's order as its projection (chainsConsistent; agreeing pairwise is not enough). Harmonizing agreeing panels
 * changes nothing (so an update that touches only panels, or replays a state, never reorders a sparse panel by
 * rebuilding the order from projections).
 */
export function ordersAgree(orders: Array<{ order: number[] | undefined; ids: number[] }>): boolean {
  for (const { order, ids } of orders) {
    if (!order) return false;
    const have = new Set(order);
    if (ids.some(c => !have.has(c))) return false;
  }
  return chainsConsistent(orders.map(o => o.order!));
}

const sameList = (a: number[] | undefined, b: number[]) => !!a && a.length === b.length && a.every((v, i) => v === b[i]);

/**
 * The orders to write so every panel of each label space shows the shared order (null: nothing to change).
 * Keys whose order this update changed lead (first panel last, so it wins); unchanged keys' orders are the base.
 */
export function harmonizeClusterOrders(before: OrderState | undefined, after: OrderState): Record<string, number[]> | null {
  if ((after.clusterOrderScope ?? DEFAULT_CLUSTER_ORDER_SCOPE) !== 'shared') return null;
  if (before && before.clusterOrder === after.clusterOrder && before.clusterAssignments === after.clusterAssignments
    && before.svSplits === after.svSplits && before.clusterGroupLabels === after.clusterGroupLabels
    && before.clusterLabelSpace === after.clusterLabelSpace
    && before.panels === after.panels && before.clusterOrderScope === after.clusterOrderScope) return null;
  const keys = rankedKeys(after).filter(k => clusterIdsOf(after.clusterAssignments?.[k]).length > 0);
  const spaces = new Map<string, string[]>();
  for (const k of keys) {
    const space = labelSpaceOf(after, k);
    if (space === null) continue;
    spaces.set(space, [...(spaces.get(space) ?? []), k]);
  }
  let patch: Record<string, number[]> | null = null;
  for (const group of spaces.values()) {
    if (group.length < 2) continue;
    if (ordersAgree(group.map(k => ({ order: after.clusterOrder?.[k], ids: clusterIdsOf(after.clusterAssignments[k]) })))) continue;
    const changed = (k: string) => !before || before.clusterOrder?.[k] !== after.clusterOrder?.[k]
      || before.clusterOrderScope !== after.clusterOrderScope;
    // The orders this update wrote lead (first panel first), then the others': one order keeping every step it can.
    const leaders = group.filter(k => changed(k) && after.clusterOrder?.[k]?.length);
    const rest = group.filter(k => !changed(k) && after.clusterOrder?.[k]?.length);
    const shared = mergeChains([...leaders, ...rest].map(k => after.clusterOrder[k]));
    for (const k of group) {
      const next = projectOrder(shared, after.clusterOrder?.[k], clusterIdsOf(after.clusterAssignments[k]));
      if (!sameList(after.clusterOrder?.[k], next)) (patch ??= {})[k] = next;
    }
  }
  return patch;
}

/**
 * Store middleware: after every update that touches cluster orders, assignments, label spaces or panels, the shared
 * order is written back (one extra set, not through this wrapper). The active cluster-tree branch takes the shared
 * orders too when the update wrote its orders (setClusterOrder/setClusterAssignments mirror into it).
 */
export const sharedClusterOrderMiddleware = (config: StateCreator<BrowserState>): StateCreator<BrowserState> => (set, get, api) => {
  const rawSet = api.setState as StoreApi<BrowserState>['setState'];
  const harmonized: typeof rawSet = (partial, replace) => {
    const before = get() as BrowserState | undefined;
    (rawSet as (p: unknown, r?: boolean) => void)(partial, replace);
    const after = get();
    const patch = harmonizeClusterOrders(before, after);
    if (!patch) return;
    const node = after.activeClusterTreeNodeId ? after.clusterTreeNodes?.[after.activeClusterTreeNodeId] : undefined;
    const nodeWritten = !!node && before?.clusterTreeNodes?.[after.activeClusterTreeNodeId!]?.order !== node.order;
    (rawSet as (p: Partial<BrowserState>) => void)({
      clusterOrder: { ...after.clusterOrder, ...patch },
      ...(node && nodeWritten ? {
        clusterTreeNodes: {
          ...after.clusterTreeNodes,
          [node.id]: {
            ...node,
            order: { ...node.order, ...Object.fromEntries(Object.entries(patch).filter(([k]) => k in (node.assignments ?? {}))) },
          },
        },
      } : {}),
    });
  };
  api.setState = harmonized;
  return config(harmonized as typeof set, get, api);
};

/** A new label space id for one fit (every panel the fit labels gets it). */
export function newLabelSpace(kind: string): string {
  const id = typeof crypto !== 'undefined' && 'randomUUID' in crypto ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`;
  return `${kind}:${id}`;
}

/** The label space most of these panels' clusters are in (a model's dynamic pass labels new panels into it). */
export function dominantLabelSpace(state: Pick<OrderState, 'clusterAssignments'> & { clusterLabelSpace?: Record<string, string> },
  keys: string[]): string | undefined {
  const counts = new Map<string, number>();
  for (const k of keys) {
    if (!clusterIdsOf(state.clusterAssignments?.[k]).length) continue;
    const space = state.clusterLabelSpace?.[k] ?? DEFAULT_LABEL_SPACE;
    counts.set(space, (counts.get(space) ?? 0) + 1);
  }
  let best: string | undefined;
  for (const [space, n] of counts) if (best === undefined || n > counts.get(best)!) best = space;
  return best;
}

/**
 * A pooled sort's order for each panel of a label space, decided once per space from the space's current shared
 * order (so the panels written one after another all take one order: a later panel's scoped merge can't lead the
 * shared order back to the old one). `scoped`: the sort reordered only some clusters (they keep the slots they had).
 */
export function sharedSortOrders(state: OrderState, answers: Array<{ stateKey: string; scoped: boolean }>):
  (stateKey: string, pooled: number[], scoped: boolean) => number[] {
  const finals = new Map<string, number[]>();
  const spaceOf = (k: string) => labelSpaceOf(state, k) ?? `own:${k}`;
  return (sk, pooled, scoped) => {
    const space = spaceOf(sk);
    if (!finals.has(space)) {
      const old = mergeChains([state.clusterOrder?.[sk] ?? [], ...otherOrdersInSpace(state, sk)]);
      const anyScoped = answers.some(a => a.scoped && spaceOf(a.stateKey) === space);
      finals.set(space, mergeScoped(old, pooled, anyScoped));
    }
    const final = finals.get(space)!;
    return scoped ? projectOrder(final, state.clusterOrder?.[sk], clusterIdsOf(state.clusterAssignments?.[sk]))
      : final.filter(c => pooled.includes(c));
  };
}

/** (utils/sortScope.ts mergeScopedSortOrder, for cluster ids.) */
function mergeScoped(previous: number[], sorted: number[], scoped: boolean): number[] {
  if (!scoped) return sorted;
  const incoming = new Set(sorted);
  const existing = new Set(previous);
  const placed = sorted.filter(id => existing.has(id));
  let next = 0;
  return [...previous.map(id => (incoming.has(id) ? placed[next++] : id)), ...sorted.filter(id => !existing.has(id))];
}

/**
 * The keys whose clusters are one numbering: those in the first key's label space (Codex round 1 #6). Panels from
 * another fit number other patterns with the same integers, so a list, chart or drag that pooled them by id would mix
 * patterns; they are left out (and counted by the caller). A key with its own space (an SV split) stands alone.
 */
export function keysInOneLabelSpace(state: Pick<OrderState, 'clusterLabelSpace' | 'svSplits' | 'clusterGroupLabels'>,
  keys: string[]): string[] {
  if (keys.length < 2) return keys;
  const of = (k: string) => labelSpaceOf(state as OrderState, k);
  const first = of(keys[0]);
  if (first === null) return [keys[0]];
  return keys.filter(k => of(k) === first);
}

/**
 * The panels a model's dynamic reassignment labels (by dataset): those its fit numbered, and panels not clustered
 * yet; a panel another fit numbered keeps its labels (Codex round 2 #3: merging one model's labels into another
 * fit's panel mixed two numberings under one space).
 */
export function modelReassignmentKeys(keyMap: Record<string, string[]>,
  state: { clusterAssignments: Record<string, Record<string, number> | undefined>; clusterLabelSpace?: Record<string, string> },
  modelSpace: string | null | undefined): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const [id, keys] of Object.entries(keyMap)) {
    const kept = keys.filter(k => !Object.keys(state.clusterAssignments[k] ?? {}).length
      || (state.clusterLabelSpace?.[k] ?? DEFAULT_LABEL_SPACE) === (modelSpace ?? DEFAULT_LABEL_SPACE));
    if (kept.length) out[id] = kept;
  }
  return out;
}
