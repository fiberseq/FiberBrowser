/**
 * The reads a dataset panel shows, as one analysis scope (every analysis uses exactly the displayed reads; Codex
 * round 3 #5, #8–#12, #19). The read track (components/tracks/read-track/ReadTrack.tsx) draws a panel's reads within:
 *
 * - its read filter (`filteredReadIds`), inside a split panel's own reads (Split into panels) where the split applies;
 * - a notebook's read filter (`set_read_filter`, keyed by dataset id);
 * - a child cluster branch's reads, for the panels the branch was computed for (`branchScopesPanel`);
 * - its cluster focus;
 * - less the reads hidden in it (Hide read, keyed by state key).
 *
 * `read_ids` is the intersection of the restrictions that apply (undefined: none apply, every read), `exclude_read_ids`
 * the hidden reads. Ids are matched by identity as the read track matches them (see shownBy and hiddenBy below).
 *
 * The read policy (Min footprints, Max gap, quality and signal filters) is not here: requests carry it through the
 * read-filter source (stores/browserStore.ts setReadFilterSource) and keys use readPolicyKeyOf.
 */
import { useSplitPanelStore, type SplitReads } from '../stores/splitPanelStore';
import { splitShowsAll } from './splitLocus';
import { panelTraits } from './panelExtensions';
import { branchScopesPanel } from './readScopes';
import { qnameOfId, recordKey, recordKeysOf } from './recordKeys';
import type { PanelConfig } from '../types';

export interface PanelScope { read_ids?: string[]; exclude_read_ids?: string[] }

export interface DisplayScopeState {
  panels?: PanelConfig[];
  chrom?: string; start?: number; end?: number;
  filteredReadIds: Record<string, Set<string> | null | undefined>;
  clusterFocus?: Record<string, Set<number> | null | undefined>;
  clusterAssignments?: Record<string, Record<string, number> | undefined>;
  jupyterReadFilter?: Record<string, string[] | null | undefined>;
  clusterTreeNodes?: Record<string, { parentId: string | null; assignments?: Record<string, unknown>; refinement?: boolean }>;
  activeClusterTreeNodeId?: string | null;
}

export type HiddenReads = Record<string, ReadonlySet<string> | undefined>;

// Identity as the read track matches it (Codex round 4 #3). A row's keys are its QNAME, its analysis id and that id's
// record key (read-track/readFilter.ts readIdKeys). A row is shown by an id set when a key, or a key without its
// native segment suffix, is in the set or names a set member's read (filterReadsByReadIdSet: `m_1` admits `m` and
// `m_2`); it is hidden when a key, or a key without its suffix, is in the set (useReadTrackData: hiding `m_1` hides
// only `m_1`, hiding a placement never hides its sibling).
const SEGMENT = /_\d+$/;
const strip = (id: string) => id.replace(SEGMENT, '');
const keysOf = (id: string): string[] => {
  const keys = [id];
  const q = qnameOfId(id);
  if (q !== id) keys.push(q);
  const rk = recordKey(id);
  if (rk && rk !== id) keys.push(rk);
  return keys;
};
const expandedSets = new WeakMap<object, Set<string>>();
function expanded(ids: ReadonlySet<string>): Set<string> {
  const hit = expandedSets.get(ids as object);
  if (hit) return hit;
  const out = new Set<string>();
  for (const id of ids) { out.add(id); out.add(strip(id)); }
  expandedSets.set(ids as object, out);
  return out;
}
/** Whether an id set (a restriction) shows the read `id` names: a record key (a graph run's label) is shown when a
 * placement of its record is (the read track colours that row by its record's label; Codex round 5). */
export const shownBy = (ids: ReadonlySet<string>, id: string) => {
  const e = expanded(ids);
  if (keysOf(id).some(k => e.has(k) || e.has(strip(k)))) return true;
  return recordKey(id) === id && recordKeysOf(ids).has(id);
};
/** Whether an id set of hidden reads hides the read `id` names. */
const hiddenBy = (gone: ReadonlySet<string>, id: string) => keysOf(id).some(k => gone.has(k) || gone.has(strip(k)));
const has = shownBy;

/** The panel of a state key (its dataset panel), if one is open. */
function panelOf(st: Pick<DisplayScopeState, 'panels'>, stateKey: string): PanelConfig | undefined {
  return (st.panels ?? []).find(p => p.contentType === 'dataset' && (p.stateKey ?? p.datasetId) === stateKey);
}

/**
 * A split panel's own reads where its split applies here (null: no split restriction): away from its locus showing
 * every read, a lifted-haplotype split (its reads are its haplotype's rows) or a panel on its own contig with no split
 * reads, none. Not yet classified (loading, error): no reads.
 */
export function splitMembership(panel: PanelConfig | undefined, stateKey: string,
  viewport: { chrom: string; start: number; end: number }, splitReads?: SplitReads): ReadonlySet<string> | null {
  if (!panel?.readSubset || panel.readSubset.rule.liftHap || panel.liftHap) return null;
  const split = splitReads ?? useSplitPanelStore.getState().reads[stateKey];
  if (panelTraits(panel).ownContig && !split) return null;
  if (splitShowsAll(panel.readSubset, viewport, panel)) return null;
  return split && (split.state === 'ready' || split.state === 'frozen') ? split.ids : new Set<string>();
}

/** The reads a panel shows, as a scope (see the module note). `viewport`: where the analysis runs (default: the
 * panel's own view, else the main view). */
export function panelDisplayScope(st: DisplayScopeState, hidden: HiddenReads, stateKey: string,
  opts: { viewport?: { chrom: string; start: number; end: number }; splitReads?: SplitReads; withFocus?: boolean;
    datasetId?: string } = {}): PanelScope {
  const panel = panelOf(st, stateKey);
  const datasetId = opts.datasetId ?? panel?.datasetId ?? stateKey;
  const viewport = opts.viewport ?? panel?.viewportOverride ?? { chrom: st.chrom ?? '', start: st.start ?? 0, end: st.end ?? 0 };
  const restrictions: Array<ReadonlySet<string> | string[]> = [];
  const filter = st.filteredReadIds[stateKey];
  if (filter) restrictions.push(filter);
  const split = splitMembership(panel, stateKey, viewport, opts.splitReads);
  if (split) restrictions.push(split);
  const notebook = st.jupyterReadFilter?.[datasetId];
  if (notebook?.length) restrictions.push(notebook);
  const assignments = st.clusterAssignments?.[stateKey] ?? {};
  const focus = opts.withFocus === false ? null : st.clusterFocus?.[stateKey];
  const branch = st.activeClusterTreeNodeId ? st.clusterTreeNodes?.[st.activeClusterTreeNodeId] : null;
  if (branchScopesPanel(branch, stateKey)) {
    // In a child branch the panel shows the branch's reads (within its focus).
    restrictions.push(Object.keys(assignments).filter(id => !focus?.size || focus.has(assignments[id])));
  } else if (focus?.size) {
    restrictions.push(Object.keys(assignments).filter(id => focus.has(assignments[id])));
  }
  const out: PanelScope = {};
  if (restrictions.length) {
    // Every restriction's ids are candidates; a candidate is kept when every restriction shows it (Codex round 4 #3:
    // the most specific identity wins, a broad first restriction neither empties nor widens the scope).
    const sets = restrictions.map(r => (Array.isArray(r) ? new Set(r) : r as ReadonlySet<string>));
    const candidates = new Set<string>();
    for (const set of sets) for (const id of set) candidates.add(id);
    const kept = [...candidates].filter(id => sets.every(set => set.has(id) || shownBy(set, id)));
    // The most specific identity: a record key goes when one of its placements is kept (the placement is the row).
    const placed = new Set(kept.filter(id => recordKey(id) && recordKey(id) !== id).map(id => recordKey(id)!));
    out.read_ids = kept.filter(id => !(recordKey(id) === id && placed.has(id)));
  }
  const gone = hidden[stateKey];
  if (gone?.size) out.exclude_read_ids = [...gone].sort();
  return out;
}

/** Whether a read is in a scope (shown in the panel). */
export function inScope(scope: PanelScope, id: string): boolean {
  if (scope.exclude_read_ids?.length && hiddenBy(new Set(scope.exclude_read_ids), id)) return false;
  return !scope.read_ids || has(new Set(scope.read_ids), id);
}

/** A panel's assignments limited to the reads it shows. */
export function assignmentsInScope(assignments: Record<string, number> | undefined, scope: PanelScope): Record<string, number> {
  const keep = scope.read_ids ? new Set(scope.read_ids) : null;
  const gone = scope.exclude_read_ids?.length ? new Set(scope.exclude_read_ids) : null;
  if (!keep && !gone) return assignments ?? {};
  return Object.fromEntries(Object.entries(assignments ?? {}).filter(([id]) =>
    (!keep || has(keep, id)) && !(gone && hiddenBy(gone, id))));
}

/** A short digest of a scope: results computed on other reads are stale. */
export function scopeDigestOf(scope: PanelScope): string {
  let h = 2166136261;
  const add = (str: string) => { for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); } };
  for (const id of [...(scope.read_ids ?? ['*'])].sort()) add(id + '\n');
  add('|');
  for (const id of scope.exclude_read_ids ?? []) add(id + '\n');
  return `${scope.read_ids?.length ?? 'all'}:${scope.exclude_read_ids?.length ?? 0}:${(h >>> 0).toString(16)}`;
}

/**
 * One request per dataset (a dataset-level fit): the union of its panels' shown reads (none when any panel shows
 * every read) and the reads hidden in every one of them.
 */
export function datasetDisplayScopes(st: DisplayScopeState, hidden: HiddenReads, keysByDataset: Record<string, string[]>):
  { readIds: Record<string, string[]>; excludeReadIds: Record<string, string[]> } {
  const readIds: Record<string, string[]> = {};
  const excludeReadIds: Record<string, string[]> = {};
  for (const [datasetId, keys] of Object.entries(keysByDataset)) {
    if (!keys.length) continue;
    const u = unionScope(keys.map(key => panelDisplayScope(st, hidden, key, { datasetId })));
    if (u.read_ids) readIds[datasetId] = u.read_ids;
    if (u.exclude_read_ids?.length) excludeReadIds[datasetId] = u.exclude_read_ids;
  }
  return { readIds, excludeReadIds };
}

/**
 * The reads several panels show between them (one fit for all of them; Codex round 4 #7): each restricted panel's
 * shown reads less its own hidden ones; with an unrestricted panel, every read except those hidden in every
 * unrestricted panel and shown by no restricted one.
 */
export function unionScope(scopes: PanelScope[]): PanelScope {
  // A scope shows a read: inside its read ids (if any) and not hidden in it.
  const sets = scopes.map(sc => ({ keep: sc.read_ids ? new Set(sc.read_ids) : null,
    gone: sc.exclude_read_ids?.length ? new Set(sc.exclude_read_ids) : null }));
  const shows = (i: number, id: string) => (!sets[i].keep || shownBy(sets[i].keep!, id)) && !(sets[i].gone && hiddenBy(sets[i].gone!, id));
  const out: PanelScope = {};
  if (scopes.every(sc => sc.read_ids !== undefined)) {
    out.read_ids = [...new Set(scopes.flatMap((sc, i) => sc.read_ids!.filter(id => shows(i, id))))].sort();
  }
  // A read hidden somewhere and shown by no panel stays out (a kept `m` must not bring back a hidden `m_1`).
  const hiddenAnywhere = new Set(scopes.flatMap(sc => sc.exclude_read_ids ?? []));
  const gone = [...hiddenAnywhere].filter(id => scopes.every((_, i) => !shows(i, id))).sort();
  if (gone.length) out.exclude_read_ids = gone;
  return out;
}

/** ``ids`` without those a scope's hidden reads name (by identity), one set built. */
function assignmentsKeys(ids: string[], scope: PanelScope): string[] {
  const kept = assignmentsInScope(Object.fromEntries(ids.map(id => [id, 0])), scope);
  return Object.keys(kept);
}

/**
 * A dataset-level result given to each of its panels for the reads that panel shows (a copy with its own filter or
 * split takes only its own reads' labels; Codex round 3 #9).
 */
export function perPanelAssignments(st: DisplayScopeState, hidden: HiddenReads, stateKeysByDataset: Record<string, string[]>,
  byDataset: (datasetId: string) => Record<string, number> | undefined): Record<string, Record<string, number>> {
  const out: Record<string, Record<string, number>> = {};
  for (const [datasetId, keys] of Object.entries(stateKeysByDataset)) {
    const assignments = byDataset(datasetId) ?? {};
    for (const key of keys) out[key] = assignmentsInScope(assignments, panelDisplayScope(st, hidden, key, { datasetId }));
  }
  return out;
}

/**
 * The projection map's clustering per request id (a sort's round: request id -> panel key): every displayed read of
 * the panel (its filter, split, notebook filter, branch, focus, without hidden reads), never narrowed to the
 * selected clusters, which are only the reads sorted (Codex round 3 #12).
 */
/**
 * The reads a projection map is laid out from, per request id, for panels whose labels are a refill pass's (the
 * pass's `written` map is the one sent): the fit's own members among the map's reads. The pass's other reads are
 * placed on that map, so its cost follows the fit, not the refilled working set (3.1.5). Panels without a live pass:
 * absent (the map of all their reads, as in 3.1.4).
 */
export function projectionMapReadIds(refillInfo: Record<string, { base?: Record<string, number>; written?: Record<string, number> }> | undefined,
  round: Record<string, string>, sent: Record<string, Record<string, number> | undefined>,
  map: Record<string, Record<string, number>>): Record<string, string[]> | undefined {
  const out: Record<string, string[]> = {};
  const own = (o: object, k: string) => Object.prototype.hasOwnProperty.call(o, k);
  for (const [id, assignments] of Object.entries(sent)) {
    const info = refillInfo?.[round[id] ?? id];
    if (!assignments || !info?.base || info.written !== assignments || !map[id]) continue;
    const base = info.base;
    const ids = Object.keys(map[id]).filter(r => own(base, r));
    if (ids.length) out[id] = ids;
  }
  if (!Object.keys(out).length) return undefined;
  // A request with an ordinary panel beside a refilled one: that panel's map is all of its reads.
  for (const id of Object.keys(map)) if (!out[id]) out[id] = Object.keys(map[id]);
  return out;
}

export function projectionMapAssignments(st: DisplayScopeState, hidden: HiddenReads, round: Record<string, string>,
  sent: Record<string, Record<string, number> | undefined>): Record<string, Record<string, number>> {
  return Object.fromEntries(Object.entries(sent)
    .filter((entry): entry is [string, Record<string, number>] => !!entry[1])
    .map(([id, a]) => [id, assignmentsInScope(a, panelDisplayScope(st, hidden, round[id] ?? id))]));
}

