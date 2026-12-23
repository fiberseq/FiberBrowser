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

export interface PanelScope {
  read_ids?: string[];
  exact_read_ids?: boolean;
  exclude_read_ids?: string[];
  filter_groups?: string[][];
  union_scopes?: PanelScope[];
  alias_keys?: Record<string, string[]>;
}

/** Whether the panel's scope is constrained by exact cluster membership (child branch or cluster focus),
 * so analysis callers must preserve exact_read_ids=true rather than ordinary suffix aliases (Round 30 M1). */
export function hasExactClusterScope(st: DisplayScopeState, stateKey: string, withFocus = true): boolean {
  const focus = withFocus ? st.clusterFocus?.[stateKey] : null;
  const branch = st.activeClusterTreeNodeId ? st.clusterTreeNodes?.[st.activeClusterTreeNodeId] : null;
  return Boolean(branchScopesPanel(branch, stateKey) || focus?.size);
}

/** Unexpanded ordinary filter group for numeric-suffix QNAMEs (preserving original identifiers
 * so backend/frontend apply the shared single-level non-sibling matching rule without
 * cross-matching siblings like read_0014 -> read_0015; Round 34 H5). */
export function ordinaryFilterGroup(ids: readonly string[] | undefined): string[] | null {
  if (!ids || ids.length === 0) return null;
  let hasOrdinarySuffix = false;
  for (const raw of ids) {
    const id = String(raw);
    if (!id.startsWith('alignment-record:') && !id.startsWith('lift-cohort:v1 ') && !id.startsWith('lift-record:v1 ') && SEGMENT.test(id)) {
      hasOrdinarySuffix = true;
      break;
    }
  }
  if (!hasOrdinarySuffix) return null;
  return [...new Set(ids.map(raw => String(raw)).filter(Boolean))].sort();
}

export interface DisplayScopeState {
  panels?: PanelConfig[];
  chrom?: string; start?: number; end?: number;
  filteredReadIds: Record<string, Set<string> | null | undefined>;
  clusterFocus?: Record<string, Set<number> | null | undefined>;
  clusterAssignments?: Record<string, Record<string, number> | undefined>;
  jupyterReadFilter?: Record<string, string[] | null | undefined>;
  clusterTreeNodes?: Record<string, { parentId: string | null; assignments?: Record<string, unknown>; refinement?: boolean }>;
  activeClusterTreeNodeId?: string | null;
  activeReadKeys?: Record<string, Record<string, string[]>>;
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
const aliasSets = new WeakMap<object, Set<string>>();
function ordinaryAliases(ids: ReadonlySet<string>): Set<string> {
  const hit = aliasSets.get(ids as object);
  if (hit) return hit;
  const out = new Set<string>();
  for (const id of ids) {
    if (!isQualifiedOrLiftedId(id)) out.add(strip(id));
  }
  aliasSets.set(ids as object, out);
  return out;
}
/** Whether an id set (a restriction) shows the read `id` names using single-level non-sibling
 * ordinary matching (exact key, base alias of a set member, or stripped key in set; never sibling
 * cross-matching; Round 34 H5), plus lifted record-key matching across linear/graph views. */
export const shownBy = (ids: ReadonlySet<string>, id: string) => {
  const aliases = ordinaryAliases(ids);
  if (keysOf(id).some(k => ids.has(k) || (!isQualifiedOrLiftedId(k) && (aliases.has(k) || ids.has(strip(k)))))) return true;
  const rk = recordKey(id);
  if (!rk) return false;
  if (rk === id) return recordKeysOf(ids).has(rk);
  const idIsPrimary = id.endsWith(',"primary"]');
  if (!idIsPrimary && graphPrimaryRecordKeysOf(ids).has(rk)) return true;
  if (idIsPrimary && !graphPrimaryRecordKeysOf(ids).has(rk) && recordKeysOf(ids).has(rk)) return true;
  return false;
};
/** Whether an id set of hidden reads hides the read `id` names (including graph-primary
 *  exclusion expansion to non-primary linear placements / record keys of that record, while
 *  keeping sibling primary orientation rows distinct; Round 42 M6). */
const hiddenBy = (gone: ReadonlySet<string>, id: string) => {
  if (keysOf(id).some(k => gone.has(k) || gone.has(strip(k)))) return true;
  const rk = recordKey(id);
  return Boolean(rk && !id.endsWith(',"primary"]') && graphPrimaryRecordKeysOf(gone).has(rk));
};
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
  if (Array.isArray(notebook)) restrictions.push(notebook);
  const assignments = st.clusterAssignments?.[stateKey] ?? {};
  const focus = opts.withFocus === false ? null : st.clusterFocus?.[stateKey];
  const branch = st.activeClusterTreeNodeId ? st.clusterTreeNodes?.[st.activeClusterTreeNodeId] : null;
  let assignedExactSet: ReadonlySet<string> | null = null;
  if (branchScopesPanel(branch, stateKey)) {
    // In a child branch the panel shows the branch's reads (within its focus).
    assignedExactSet = new Set(Object.keys(assignments).filter(id => !focus?.size || focus.has(assignments[id])));
    restrictions.push(assignedExactSet);
  } else if (focus?.size) {
    assignedExactSet = new Set(Object.keys(assignments).filter(id => focus.has(assignments[id])));
    restrictions.push(assignedExactSet);
  }
  const out: PanelScope = {};
  if (restrictions.length) {
    const sets = restrictions.map(r => (Array.isArray(r) ? new Set(r) : r as ReadonlySet<string>));
    const isPureQual = (s: ReadonlySet<string>) => s.size > 0 && [...s].every(id => id.startsWith('alignment-record:'));
    const hasQual = (s: ReadonlySet<string>) => [...s].some(id => id.startsWith('alignment-record:'));
    const pureQual = sets.filter(isPureQual);
    const nonPureQual = sets.filter(s => !isPureQual(s));
    const hasMixedQualScope = sets.length > 1 && sets.some(hasQual) && (nonPureQual.length > 0);
    if (hasMixedQualScope) {
      // Genuinely mixed qualified alignment-record + QNAME restrictions (Round 26 M3 / Round 35 M7):
      // when an exact focused/branched cluster cohort is active, keep it as exact `read_ids` +
      // `exact_read_ids: true` and emit ONLY user restrictions as `filter_groups` so exact focus
      // never downgrades to an ordinary alias-matching group.
      const userSets = assignedExactSet !== null ? sets.filter(s => s !== assignedExactSet) : sets;
      const userPureQual = userSets.filter(isPureQual);
      const userNonPureQual = userSets.filter(s => !isPureQual(s));
      let interQual: Set<string> | null = null;
      if (userPureQual.length > 0) {
        const ordered = [...userPureQual].sort((a, b) => a.size - b.size);
        const [smallest, ...rest] = ordered;
        interQual = new Set<string>();
        for (const id of smallest) if (rest.every(s => s.has(id))) interQual.add(id);
      }
      if (
        (assignedExactSet !== null && assignedExactSet.size === 0)
        || (interQual && interQual.size === 0)
        || userNonPureQual.some(s => s.size === 0)
      ) {
        out.read_ids = [];
        if (assignedExactSet !== null) out.exact_read_ids = true;
      } else {
        const groups: string[][] = [];
        if (interQual) groups.push([...interQual].sort());
        for (const s of userNonPureQual) {
          groups.push([...s].sort());
        }
        if (groups.length > 0) out.filter_groups = groups;
        if (assignedExactSet !== null) {
          out.read_ids = [...assignedExactSet].sort();
          out.exact_read_ids = true;
        }
      }
    } else if (
      sets.length > 1
      && assignedExactSet === null
      && nonPureQual.length === sets.length
      && sets.some(s => [...s].some(id => !id.startsWith('alignment-record:') && !id.startsWith('lift-cohort:v1 ') && !id.startsWith('lift-record:v1 ') && SEGMENT.test(id)))
    ) {
      // Multiple ordinary restrictions with numeric-suffix aliases (e.g. r_1 AND r_1_2):
      // preserve each restriction as its own unexpanded conjunctive group evaluated with
      // single-level non-sibling ordinary matching (Round 31 M6 / Round 34 H5).
      if (sets.some(s => s.size === 0)) {
        out.read_ids = [];
      } else {
        out.filter_groups = sets.map(s => [...s].sort());
      }
    }
    if (out.read_ids === undefined && out.filter_groups === undefined) {
      if (pureQual.length > 1 && nonPureQual.length === 0) {
        const ordered = [...pureQual].sort((a, b) => a.size - b.size);
        const [smallest, ...rest] = ordered;
        out.read_ids = [...smallest].filter(id => rest.every(s => s.has(id))).sort();
      } else {
        // Every restriction's ids are candidates; a candidate is kept when every restriction shows it (Codex round 4 #3:
        // the most specific identity wins, a broad first restriction neither empties nor widens the scope).
        // Only consult displayed activeReadKeys aliases for mixed qualified+QNAME scopes so ordinary filters
        // never change their clustering population with the currently displayed sample (Round 30 M2).
        const rowAliases = hasMixedQualScope ? st.activeReadKeys?.[stateKey] : undefined;
        const matchesAssignedExact = (set: ReadonlySet<string>, id: string): boolean => matchesExactId(set, id);
        const shownByWithAliases = (set: ReadonlySet<string>, id: string): boolean => {
          if (set === assignedExactSet) return matchesAssignedExact(set, id);
          if (set.has(id) || shownBy(set, id)) return true;
          const aliases = rowAliases && Object.prototype.hasOwnProperty.call(rowAliases, id) ? rowAliases[id] : undefined;
          return Boolean(Array.isArray(aliases) && aliases.some(k => set.has(k) || shownBy(set, k)));
        };
        const candidates = new Set<string>();
        for (const set of sets) for (const id of set) candidates.add(id);
        if (rowAliases) {
          for (const id of Object.keys(rowAliases)) candidates.add(id);
        }
        const kept = [...candidates].filter(id => sets.every(set => shownByWithAliases(set, id)));
        // The most specific identity: drop a broad record key (or graph-primary) ONLY when at least
        // one input set narrows that record to linear placements (or graph-primary) without ALSO
        // containing a broad alternative for the same record (rk, or its QNAME in an ordinary set).
        // This drops disjoint linear intersections ({chain0} ∩ {chain1} ∩ {rk} -> []) while keeping
        // valid broad alternatives ({rk} ∩ {rk, chain0} or {rk} ∩ {qname, chain0} -> keeps rk; Round 42 H9 / Round 43 M3).
        const isGraphPrimary = (id: string) => id.startsWith('lift-cohort:v1 ') && id.endsWith(',"primary"]');
        const setBroadlyMatchesRecord = (set: ReadonlySet<string>, rk: string): boolean => {
          if (set.has(rk)) return true;
          if (set === assignedExactSet) return false;
          const qn = qnameOfId(rk);
          return Boolean(qn && (set.has(qn) || set.has(qn.replace(/_\d+$/, ''))));
        };
        const narrowlyLinearRecords = new Set<string>();
        const narrowlyGraphPrimaryRecords = new Set<string>();
        for (const set of sets) {
          const linearInSet = new Set<string>();
          const gpInSet = new Set<string>();
          for (const id of set) {
            const rk = recordKey(id);
            if (!rk || rk === id) continue;
            if (isGraphPrimary(id)) gpInSet.add(rk);
            else linearInSet.add(rk);
          }
          for (const rk of linearInSet) {
            if (!setBroadlyMatchesRecord(set, rk) && !gpInSet.has(rk)) narrowlyLinearRecords.add(rk);
          }
          for (const rk of gpInSet) {
            if (!setBroadlyMatchesRecord(set, rk)) narrowlyGraphPrimaryRecords.add(rk);
          }
        }
        out.read_ids = kept.filter(id => {
          const rk = recordKey(id);
          if (!rk) return true;
          if (rk === id) return !narrowlyLinearRecords.has(id) && !narrowlyGraphPrimaryRecords.has(id);
          if (isGraphPrimary(id)) return !narrowlyLinearRecords.has(rk);
          return true;
        });
        if (assignedExactSet !== null && !hasMixedQualScope) {
          out.exact_read_ids = true;
        }
      }
    }
  }
  const gone = hidden[stateKey];
  if (gone?.size) out.exclude_read_ids = [...gone].sort();
  // Preserve displayed alias keys whenever opaque qualified IDs exist in activeReadKeys,
  // filter_groups, or assignments so even a first fit without prior assignments retains
  // alias mappings for ordinary filters and exclusions (Round 34 M7 / Round 36 M3).
  const activeAliases = st.activeReadKeys?.[stateKey];
  if (activeAliases && Object.keys(activeAliases).length > 0 && (
    Object.keys(activeAliases).some(k => k.startsWith('alignment-record:'))
    || out.filter_groups?.some(g => g.some(x => x.startsWith('alignment-record:')))
    || Object.keys(assignments).some(k => k.startsWith('alignment-record:'))
  )) {
    out.alias_keys = activeAliases;
  }
  return out;
}

const isQualifiedOrLiftedId = (id: string): boolean =>
  id.startsWith('alignment-record:') || id.startsWith('lift-cohort:v1 ') || id.startsWith('lift-record:v1 ');

const graphPrimaryRecordKeysCache = new WeakMap<ReadonlySet<string>, ReadonlySet<string>>();
function graphPrimaryRecordKeysOf(set: ReadonlySet<string>): ReadonlySet<string> {
  let cached = graphPrimaryRecordKeysCache.get(set);
  if (cached) return cached;
  const keys = new Set<string>();
  for (const id of set) {
    if (id.endsWith(',"primary"]')) {
      const rk = recordKey(id);
      if (rk) keys.add(rk);
    }
  }
  graphPrimaryRecordKeysCache.set(set, keys);
  return keys;
}

/** Exact identity match (for focused/branched cluster scopes): never re-expands numeric-suffix aliases,
 * while still matching lifted record keys and graph "primary" rows in BOTH directions across linear
 * and graph views (Round 33 M5 / Round 38 M11). */
export function matchesExactId(set: ReadonlySet<string>, id: string): boolean {
  if (set.has(id)) return true;
  const rk = recordKey(id);
  if (!rk) return false;
  if (set.has(rk)) return true;
  if (rk === id) return recordKeysOf(set).has(rk);
  const idIsPrimary = id.endsWith(',"primary"]');
  if (!idIsPrimary && graphPrimaryRecordKeysOf(set).has(rk)) return true;
  if (idIsPrimary && !graphPrimaryRecordKeysOf(set).has(rk) && recordKeysOf(set).has(rk)) return true;
  return false;
}

/** Single-group conjunctive filter predicate matching backend `read_matches_ordinary_filter`:
 * single-level non-sibling ordinary matching plus exact/record-key matching (Round 34 H5). */
function matchesFilterGroup(group: ReadonlySet<string>, id: string, extraKeys?: readonly string[]): boolean {
  if (shownBy(group, id)) return true;
  return Boolean(extraKeys && extraKeys.some(k => shownBy(group, k)));
}

interface CompiledScope {
  keep: ReadonlySet<string> | null;
  exact: boolean;
  gone: ReadonlySet<string> | null;
  groups: ReadonlySet<string>[] | null;
  pureQualGroups: ReadonlySet<string>[];
  ordinaryGroups: ReadonlySet<string>[];
  unionBranches: CompiledScope[] | null;
  aliasKeys: Record<string, string[]> | null;
}

function compileScope(scope: PanelScope): CompiledScope {
  const groups = scope.filter_groups?.length ? scope.filter_groups.map(g => new Set(g)) : null;
  const pureQualGroups: ReadonlySet<string>[] = [];
  const ordinaryGroups: ReadonlySet<string>[] = [];
  if (groups) {
    for (const g of groups) {
      let allQual = g.size > 0;
      for (const x of g) {
        if (!x.startsWith('alignment-record:')) {
          allQual = false;
          break;
        }
      }
      if (allQual) pureQualGroups.push(g);
      else ordinaryGroups.push(g);
    }
  }
  return {
    keep: scope.read_ids ? new Set(scope.read_ids) : null,
    exact: Boolean(scope.exact_read_ids),
    gone: scope.exclude_read_ids?.length ? new Set(scope.exclude_read_ids) : null,
    groups,
    pureQualGroups,
    ordinaryGroups,
    unionBranches: scope.union_scopes?.length ? scope.union_scopes.map(compileScope) : null,
    aliasKeys: scope.alias_keys ?? null,
  };
}

function isExcludedByCompiled(c: CompiledScope, id: string): boolean {
  const extraKeys = c.aliasKeys && Object.prototype.hasOwnProperty.call(c.aliasKeys, id) ? c.aliasKeys[id] : undefined;
  return Boolean(c.gone && (hiddenBy(c.gone, id) || Boolean(extraKeys && extraKeys.some(k => hiddenBy(c.gone!, k)))));
}

function matchesCompiledScope(c: CompiledScope, id: string): boolean {
  const extraKeys = c.aliasKeys && Object.prototype.hasOwnProperty.call(c.aliasKeys, id) ? c.aliasKeys[id] : undefined;
  if (c.gone && (hiddenBy(c.gone, id) || Boolean(extraKeys && extraKeys.some(k => hiddenBy(c.gone!, k))))) {
    return false;
  }
  if (c.unionBranches && !c.unionBranches.some(b => matchesCompiledScope(b, id))) {
    return false;
  }
  // Always enforce keep (both exact parent/branch/focus AND ordinary read_ids) independently
  // of conjunctive filter_groups so explicit read_ids + filter_groups never drops either
  // restriction (Round 35 H5 / Round 37 H9).
  if (c.keep) {
    if (c.exact) {
      if (!matchesExactId(c.keep, id)) return false;
    } else if (!(has(c.keep, id) || Boolean(extraKeys && extraKeys.some(k => has(c.keep!, k))))) {
      return false;
    }
  }
  if (c.groups) {
    if (id.startsWith('alignment-record:')) {
      // Precomputed group classification avoids quadratic per-assignment set traversal.
      // Check direct membership g.has(id) on mixed groups BEFORE requiring alias keys so
      // directly named alignment-record IDs in mixed groups like [[A, "wanted"]] are kept
      // without needing aliases, while unverifiable ordinary conjuncts stay rejected (Round 36 M5 / Round 37 M9).
      for (const g of c.pureQualGroups) {
        if (!g.has(id)) return false;
      }
      for (const g of c.ordinaryGroups) {
        if (g.has(id)) continue;
        if (!extraKeys || extraKeys.length === 0) return false;
        if (!matchesFilterGroup(g, id, extraKeys)) return false;
      }
      return true;
    }
    return c.groups.every(g => matchesFilterGroup(g, id, extraKeys));
  }
  return true;
}

/** Compile a PanelScope once before looping over many candidate read IDs (Round 35 M9 / Round 36 M4). */
export function compileScopePredicate(scope: PanelScope): {
  match: (id: string) => boolean;
  isExcluded: (id: string) => boolean;
} {
  const compiled = compileScope(scope);
  return {
    match: (id: string) => matchesCompiledScope(compiled, id),
    isExcluded: (id: string) => isExcludedByCompiled(compiled, id),
  };
}

/** Compile a PanelScope once before looping over many candidate read IDs (Round 35 M9). */
export function compileScopeMatcher(scope: PanelScope): (id: string) => boolean {
  return compileScopePredicate(scope).match;
}

/** Whether a read is in a scope (shown in the panel). */
export function inScope(scope: PanelScope, id: string): boolean {
  return matchesCompiledScope(compileScope(scope), id);
}

/** A panel's assignments limited to the reads it shows. */
export function assignmentsInScope(assignments: Record<string, number> | undefined, scope: PanelScope): Record<string, number> {
  const compiled = compileScope(scope);
  if (!compiled.keep && !compiled.gone && !compiled.groups && !compiled.unionBranches) return assignments ?? {};
  return Object.fromEntries(Object.entries(assignments ?? {}).filter(([id]) => matchesCompiledScope(compiled, id)));
}

/** A short digest of a scope: results computed on other reads are stale. */
export function scopeDigestOf(scope: PanelScope): string {
  let h = 2166136261;
  const add = (str: string) => { for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); } };
  for (const id of [...(scope.read_ids ?? ['*'])].sort()) add(id + '\n');
  add('|');
  for (const id of scope.exclude_read_ids ?? []) add(id + '\n');
  if (scope.exact_read_ids) add('=exact\n');
  if (scope.filter_groups?.length) {
    add('#');
    for (const grp of scope.filter_groups) {
      for (const id of [...grp].sort()) add(id + '\n');
      add(';');
    }
  }
  if (scope.union_scopes?.length) {
    add('U');
    for (const sub of scope.union_scopes) {
      add(scopeDigestOf(sub) + ',');
    }
  }
  const exTag = scope.exact_read_ids ? ':x' : '';
  const gTag = scope.filter_groups?.length ? `:g${scope.filter_groups.map(g => g.length).join(',')}` : '';
  const uTag = scope.union_scopes?.length ? `:u${scope.union_scopes.length}` : '';
  return `${scope.read_ids?.length ?? 'all'}:${scope.exclude_read_ids?.length ?? 0}${exTag}${gTag}${uTag}:${(h >>> 0).toString(16)}`;
}

/**
 * One request per dataset (a dataset-level fit): the union of its panels' shown reads (none when any panel shows
 * every read) and the reads hidden in every one of them.
 */
function wireScope(sc: PanelScope): PanelScope {
  const out: PanelScope = {};
  if (sc.read_ids !== undefined) out.read_ids = [...sc.read_ids];
  if (sc.exact_read_ids) out.exact_read_ids = true;
  if (sc.filter_groups?.length) out.filter_groups = sc.filter_groups.map(g => [...g]);
  if (sc.union_scopes?.length) out.union_scopes = sc.union_scopes.map(wireScope);
  if (sc.exclude_read_ids?.length) out.exclude_read_ids = [...sc.exclude_read_ids];
  return out;
}

export function datasetDisplayScopes(st: DisplayScopeState, hidden: HiddenReads, keysByDataset: Record<string, string[]>):
  { readIds: Record<string, string[]>; excludeReadIds: Record<string, string[]>; readScopes: Record<string, PanelScope> } {
  const readIds: Record<string, string[]> = {};
  const excludeReadIds: Record<string, string[]> = {};
  const readScopes: Record<string, PanelScope> = {};
  for (const [datasetId, keys] of Object.entries(keysByDataset)) {
    if (!keys.length) continue;
    const u = unionScope(keys.map(key => panelDisplayScope(st, hidden, key, { datasetId })));
    if (u.read_ids) readIds[datasetId] = u.read_ids;
    if (u.exclude_read_ids?.length) excludeReadIds[datasetId] = u.exclude_read_ids;
    if (
      u.read_ids !== undefined
      || Boolean(u.exact_read_ids)
      || Boolean(u.filter_groups?.length)
      || Boolean(u.union_scopes?.length)
      || Boolean(u.exclude_read_ids?.length)
    ) {
      readScopes[datasetId] = wireScope(u);
    }
  }
  return { readIds, excludeReadIds, readScopes };
}

/**
 * The reads several panels show between them (one fit for all of them; Codex round 4 #7): each restricted panel's
 * shown reads less its own hidden ones; with an unrestricted panel, every read except those hidden in every
 * unrestricted panel and shown by no restricted one.
 */
function cloneScope(sc: PanelScope): PanelScope {
  const out: PanelScope = {};
  if (sc.read_ids !== undefined) out.read_ids = [...sc.read_ids];
  if (sc.exact_read_ids) out.exact_read_ids = true;
  if (sc.filter_groups?.length) out.filter_groups = sc.filter_groups.map(g => [...g]);
  if (sc.union_scopes?.length) out.union_scopes = sc.union_scopes.map(cloneScope);
  if (sc.exclude_read_ids?.length) out.exclude_read_ids = [...sc.exclude_read_ids];
  if (sc.alias_keys) out.alias_keys = sc.alias_keys;
  return out;
}

export function unionScope(scopes: PanelScope[]): PanelScope {
  if (scopes.length === 0) return {};
  if (scopes.length === 1) return cloneScope(scopes[0]);
  // A scope shows a read via the shared predicate (honoring exact_read_ids, filter_groups, union_scopes, and exclude_read_ids).
  const compiled = scopes.map(compileScope);
  const shows = (i: number, id: string) => matchesCompiledScope(compiled[i], id);
  const out: PanelScope = {};
  const isRestricted = (sc: PanelScope) =>
    sc.read_ids !== undefined || Boolean(sc.filter_groups?.length) || Boolean(sc.union_scopes?.length);
  const hiddenAnywhere = new Set(scopes.flatMap(sc => sc.exclude_read_ids ?? []));
  const allSimpleReadIds = scopes.every(
    sc => sc.read_ids !== undefined && !sc.filter_groups?.length && !sc.union_scopes?.length,
  );
  // Whenever branch-specific exclusions interact with a restricted branch that shows an excluded
  // identity — directly, via single-level numeric parent alias (e.g. [{exclude:['r']},{read_ids:['r_1_2']}]
  // where r_1 is restored), via alias_keys (e.g. qualified alignment-record with QNAME 'r'), or
  // across opaque qualified/ordinary namespaces — preserve complete disjunctive branches (Round 36 H4 / Round 37 M5 / Round 38 M10).
  const hiddenHasNonQual = [...hiddenAnywhere].some(id => !id.startsWith('alignment-record:'));
  const hiddenHasQual = [...hiddenAnywhere].some(id => id.startsWith('alignment-record:'));
  const collectPositiveIds = (sc: PanelScope): Array<{ id: string; exact: boolean; aliases?: Record<string, string[]> }> => {
    const res: Array<{ id: string; exact: boolean; aliases?: Record<string, string[]> }> = [];
    const exact = Boolean(sc.exact_read_ids);
    for (const pid of sc.read_ids ?? []) res.push({ id: pid, exact, aliases: sc.alias_keys });
    for (const grp of sc.filter_groups ?? []) for (const pid of grp) res.push({ id: pid, exact: false, aliases: sc.alias_keys });
    for (const sub of sc.union_scopes ?? []) res.push(...collectPositiveIds(sub));
    return res;
  };
  const restrictedRestoresHidden = (sc: PanelScope, idx: number): boolean => {
    if (!isRestricted(sc)) return false;
    if ([...hiddenAnywhere].some(id => shows(idx, id))) return true;
    for (const { id: pid, exact, aliases } of collectPositiveIds(sc)) {
      if (hiddenBy(hiddenAnywhere, pid) && shows(idx, pid)) return true;
      // Non-exact ordinary positive ID like 'r_1_2' also restores its single-level stripped parent 'r_1',
      // which may be hidden by 'r' in another branch (Round 38 M10 / Round 39 M9 nested union_scopes).
      if (!exact && !isQualifiedOrLiftedId(pid)) {
        const parent = pid.replace(SEGMENT, '');
        if (parent && parent !== pid && hiddenBy(hiddenAnywhere, parent) && shows(idx, parent)) return true;
      }
      // Qualified alias map (e.g. alignment-record whose QNAME is 'r') or cross-namespace opaque ID:
      if (aliases && Object.prototype.hasOwnProperty.call(aliases, pid)) {
        if (aliases[pid].some(alias => hiddenBy(hiddenAnywhere, alias)) && shows(idx, pid)) return true;
      }
      if (pid.startsWith('alignment-record:') && hiddenHasNonQual) return true;
      if (!pid.startsWith('alignment-record:') && hiddenHasQual) return true;
    }
    return false;
  };
  // Exclusion-only branches can also conflict across single-level numeric suffixes, across
  // mixed qualified alignment-record vs ordinary QNAME exclusions, OR across lifted graph-primary
  // vs linear-placement exclusions for the same record (e.g. panel A excludes chain0 and panel B
  // excludes graph-primary; Round 39 M9 / Round 40 M6 / Round 41 M5).
  const liftedExclByRecord = new Map<string, Set<string>>();
  for (const hid of hiddenAnywhere) {
    const rk = recordKey(hid);
    if (!rk) continue;
    let bucket = liftedExclByRecord.get(rk);
    if (!bucket) { bucket = new Set(); liftedExclByRecord.set(rk, bucket); }
    bucket.add(hid);
  }
  const liftedExclConflict = [...hiddenAnywhere].some(hid => {
    const rk = recordKey(hid);
    if (!rk) return false;
    const allExplicitlyHideHid = scopes.every(sc => (sc.exclude_read_ids ?? []).includes(hid));
    if (allExplicitlyHideHid) return false;
    const allHideHid = scopes.every((_, i) => !shows(i, hid));
    const sharesRecordWithOtherExcl = (liftedExclByRecord.get(rk)?.size ?? 0) > 1;
    return allHideHid || sharesRecordWithOtherExcl;
  });
  const exclusionAliasConflict = (hiddenHasQual && hiddenHasNonQual) || liftedExclConflict || (hiddenAnywhere.size > 0 && [...hiddenAnywhere].some(hid => {
    if (isQualifiedOrLiftedId(hid) || !SEGMENT.test(hid)) return false;
    const allHideHid = scopes.every((_, i) => !shows(i, hid));
    if (!allHideHid) return false;
    const allExplicitlyHideHid = scopes.every(sc => (sc.exclude_read_ids ?? []).includes(hid));
    return !allExplicitlyHideHid;
  }));
  const hasConflictingExclusions = (hiddenAnywhere.size > 0 && scopes.some(isRestricted) && (
    scopes.some((sc, i) => restrictedRestoresHidden(sc, i))
    || scopes.some(sc => Boolean(sc.exclude_read_ids?.length) && (
      Boolean(sc.filter_groups?.length)
      || Boolean(sc.union_scopes?.length)
      || (!sc.exact_read_ids && Boolean(sc.read_ids?.some(id => !isQualifiedOrLiftedId(id) && SEGMENT.test(id))))
    ))
  )) || exclusionAliasConflict;
  if (hasConflictingExclusions) {
    out.union_scopes = scopes.map(cloneScope);
  } else if (allSimpleReadIds && (scopes.every(sc => Boolean(sc.exact_read_ids)) || scopes.every(sc => !sc.exact_read_ids))) {
    out.read_ids = [...new Set(scopes.flatMap((sc, i) => sc.read_ids!.filter(id => shows(i, id))))].sort();
    if (scopes.every(sc => Boolean(sc.exact_read_ids))) out.exact_read_ids = true;
  } else if (scopes.every(isRestricted)) {
    // Preserve exact multi-panel disjunction when scopes use conjunctive filter_groups or mixed
    // exact/ordinary semantics so unionScope never silently collapses to unrestricted `{}` (Round 34 M6).
    const firstGroups = scopes[0].filter_groups;
    const sameGroups = Boolean(firstGroups?.length)
      && scopes.every(sc =>
        !sc.union_scopes?.length
        && !sc.exact_read_ids
        && JSON.stringify(sc.filter_groups ?? null) === JSON.stringify(firstGroups),
      );
    if (sameGroups && firstGroups) {
      out.filter_groups = firstGroups.map(g => [...g]);
    } else {
      out.union_scopes = scopes.map(cloneScope);
    }
  }
  // When simplified (no conflicting branch exclusions), a read hidden somewhere and shown by no
  // panel stays out globally (a kept `m` must not bring back a hidden `m_1`).
  if (!out.union_scopes && hiddenAnywhere.size > 0) {
    const gone = [...hiddenAnywhere].filter(id => scopes.every((_, i) => !shows(i, id))).sort();
    if (gone.length) out.exclude_read_ids = gone;
  }
  // Merge active qualified alias maps across all input scopes so simplified unions keep matching
  // opaque alignment-record identities against ordinary filters/exclusions (Round 35 M5).
  const mergedAliases: Record<string, string[]> = {};
  let hasAliases = false;
  for (const sc of scopes) {
    if (!sc.alias_keys) continue;
    for (const [k, vals] of Object.entries(sc.alias_keys)) {
      hasAliases = true;
      const prev = mergedAliases[k];
      mergedAliases[k] = prev ? [...new Set([...prev, ...vals])] : [...vals];
    }
  }
  if (hasAliases) out.alias_keys = mergedAliases;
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

