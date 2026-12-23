/**
 * The State rules tab's saved configuration (session key `stateRules`): the rule set, the anchors (mode, TSS/TES,
 * picked genes, BED / table paths), options and the last run's table (small: anchors × states × datasets), so a
 * restored session shows its results and its feature sets. Pure: no store import.
 */
import { ILLUSTRATIVE_RULES, normalizeRuleSet, type StateRuleSet } from './schema';
import { normalizeAnchor } from './anchors';
import type { JointRow, StateAnchor, StateTableRow } from './engine';
import { signalFilterUrl } from '../../utils/signalFilters';

export type AnchorMode = 'genes' | 'picked' | 'bed' | 'table';
export const ANCHOR_MODES: AnchorMode[] = ['genes', 'picked', 'bed', 'table'];

export interface StateRun {
  at: number;
  mode: 'rules' | 'precomputed';
  chrom: string;
  start: number;
  end: number;
  datasets: string[];
  anchors: StateAnchor[];
  table: StateTableRow[];
  /** The rule set the run used (the provider's hits carry it, so a hit's states never depend on later edits). */
  rules: StateRuleSet;
  readCount: number;
  truncated: Record<string, number>;
  /** Records left out per dataset (a call the region cut that no labelling can read whole). */
  /** Reads evaluated on a call the region cut (no whole span from their source), per dataset (audit 63 e8). */
  clipped?: Record<string, number>;
  /** The read filters the run read with (stateRunReadFilters, 3.2): the tab says when the view's differ. */
  readFilters?: string;
  /** The rule set as written (before precomputed evaluation) and the view the run spanned: a selected hit replays the
   *  run's own query with them (audit 63 e2). */
  sourceRules?: StateRuleSet;
  view?: [number, number];
  /** The reads hidden with Hide read the run left out ({dataset: ids}); a hub replay leaves them out too (merge audit 63). */
  hiddenReads?: Record<string, string[]>;
  /** The reads the panels showed when they restricted them (Keep only, focus); a replay keeps to them (3.1.4 merge #7). */
  shownReads?: Record<string, string[]>;
  /** The Python engine's table for the same input equalled this one (the server's check). */
  engineCheck?: 'equal' | 'differs' | null;
  layers?: Record<string, string[]>;
  joint?: { a: string; b: string; rows: JointRow[] } | null;
  /** The notebook request (set_state_rules(run=True)) this run answered, if any. */
  request?: string;
}

/** A notebook's run request and what became of it (BrowserClient.set_state_rules waits for it, audit 63 C-21). */
export interface StateRunRequest { id: string; status: 'pending' | 'running' | 'done' | 'error' | 'refused'; message?: string; at: number }

export interface StateRulesConfig {
  rules: StateRuleSet;
  /** The rule-set file last loaded or saved (typed path; never a native dialog). */
  path: string;
  anchorMode: AnchorMode;
  kinds: Array<'tss' | 'tes'>;
  pickedGenes: string[];
  bedPath: string;
  tablePath: string;
  /** BED sites: the interval's centre (default) or its strand-aware start. */
  bedAnchor: 'centre' | 'start';
  /** Put the states on the reads as layers st_<id> when a run finishes. */
  makeLayers: boolean;
  /** The state the editor shows. */
  editing: string | null;
  lastRun: StateRun | null;
  /** The last notebook run request's outcome. */
  runRequest?: StateRunRequest | null;
  /** Notebook run requests a newer one replaced before they finished (newest last; transient, as runRequest). */
  replacedRequests?: string[];
  /** Every notebook run request's final outcome (newest last, capped; transient, as runRequest): a request that
   *  failed and then lost the slot to a newer one still reads back its failure (audit 63 e4). */
  requestOutcomes?: RequestOutcome[];
}

/** What became of one notebook run request once it ended. */
export interface RequestOutcome { id: string; status: 'done' | 'error' | 'replaced' | 'refused'; message?: string }
const OUTCOME_CAP = 200;

export const DEFAULT_CONFIG: StateRulesConfig = {
  rules: ILLUSTRATIVE_RULES, path: '', anchorMode: 'genes', kinds: ['tss'], pickedGenes: [], bedPath: '', tablePath: '',
  bedAnchor: 'centre', makeLayers: true, editing: null, lastRun: null,
};

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const str = (v: unknown, max = 4096) => (typeof v === 'string' ? v.slice(0, max) : '');

function normalizeRun(v: unknown): StateRun | null {
  if (!isObj(v) || !Array.isArray(v.table) || typeof v.chrom !== 'string') return null;
  const anchors = (Array.isArray(v.anchors) ? v.anchors : []).map(normalizeAnchor).filter((a): a is StateAnchor => a !== null)
    .filter((a, i, all) => all.findIndex(b => b.id === a.id) === i);   // one per id (a saved run from before audit 63 e4)
  const table = (v.table as unknown[]).filter(isObj).map(r => ({
    anchor: str(r.anchor), state: str(r.state), dataset: str(r.dataset), k: Number(r.k) || 0, n: Number(r.n) || 0,
    share: typeof r.share === 'number' ? r.share : null, lo: typeof r.lo === 'number' ? r.lo : null, hi: typeof r.hi === 'number' ? r.hi : null,
  }));
  return {
    at: Number(v.at) || 0, mode: v.mode === 'precomputed' ? 'precomputed' : 'rules', chrom: v.chrom,
    start: Number(v.start) || 0, end: Number(v.end) || 0,
    datasets: Array.isArray(v.datasets) ? v.datasets.filter((d): d is string => typeof d === 'string') : [],
    anchors, table, rules: normalizeRuleSet(v.rules), readCount: Number(v.readCount) || 0,
    truncated: isObj(v.truncated) ? Object.fromEntries(Object.entries(v.truncated).filter(([, n]) => typeof n === 'number')) as Record<string, number> : {},
    ...(isObj(v.clipped) && Object.keys(v.clipped).length ? { clipped: Object.fromEntries(Object.entries(v.clipped).filter(([, n]) => typeof n === 'number')) as Record<string, number> } : {}),
    engineCheck: v.engineCheck === 'equal' || v.engineCheck === 'differs' ? v.engineCheck : null,
    ...(typeof v.readFilters === 'string' ? { readFilters: v.readFilters } : {}),
    ...(typeof v.request === 'string' ? { request: v.request } : {}),
    // The reads hidden with Hide read when the run ran, per dataset: a replay leaves them out (Codex r2 #1).
    ...(isObj(v.hiddenReads) ? (() => {
      const h = Object.fromEntries(Object.entries(v.hiddenReads).filter(([, ids]) => Array.isArray(ids))
        .map(([d, ids]) => [d, (ids as unknown[]).filter((x): x is string => typeof x === 'string')] as [string, string[]])
        .filter(([, ids]) => ids.length));
      return Object.keys(h).length ? { hiddenReads: h } : {};
    })() : {}),
    ...(isObj(v.shownReads) ? (() => {
      const h = Object.fromEntries(Object.entries(v.shownReads).filter(([, ids]) => Array.isArray(ids))
        .map(([d, ids]) => [d, (ids as unknown[]).filter((x): x is string => typeof x === 'string')] as [string, string[]]));
      return Object.keys(h).length ? { shownReads: h } : {};
    })() : {}),
    ...(isObj(v.sourceRules) ? { sourceRules: normalizeRuleSet(v.sourceRules) } : {}),
    ...(Array.isArray(v.view) && v.view.length === 2 && v.view.every(x => typeof x === 'number') ? { view: [v.view[0], v.view[1]] as [number, number] } : {}),
    joint: isObj(v.joint) && typeof v.joint.a === 'string' && typeof v.joint.b === 'string' && Array.isArray(v.joint.rows)
      ? { a: v.joint.a, b: v.joint.b, rows: v.joint.rows as JointRow[] } : null,
  };
}

const REQUEST_STATUSES = ['pending', 'running', 'done', 'error', 'refused'] as const;
function normalizeRequest(v: unknown): StateRunRequest | null {
  if (!isObj(v) || typeof v.id !== 'string' || !REQUEST_STATUSES.includes(v.status as never)) return null;
  return { id: str(v.id, 200), status: v.status as StateRunRequest['status'], at: Number(v.at) || 0,
    ...(typeof v.message === 'string' ? { message: str(v.message, 2000) } : {}) };
}

export function normalizeConfig(v: unknown): StateRulesConfig {
  if (!isObj(v)) return { ...DEFAULT_CONFIG };
  const kinds = (Array.isArray(v.kinds) ? v.kinds : []).filter((k): k is 'tss' | 'tes' => k === 'tss' || k === 'tes');
  return {
    rules: 'rules' in v ? normalizeRuleSet(v.rules) : ILLUSTRATIVE_RULES,
    path: str(v.path),
    anchorMode: ANCHOR_MODES.includes(v.anchorMode as AnchorMode) ? v.anchorMode as AnchorMode : 'genes',
    kinds: kinds.length ? [...new Set(kinds)] : ['tss'],
    pickedGenes: (Array.isArray(v.pickedGenes) ? v.pickedGenes : []).filter((g): g is string => typeof g === 'string' && !!g.trim()).slice(0, 500),
    bedPath: str(v.bedPath), tablePath: str(v.tablePath),
    bedAnchor: v.bedAnchor === 'start' ? 'start' : 'centre',
    makeLayers: v.makeLayers !== false,
    editing: typeof v.editing === 'string' ? v.editing : null,
    lastRun: normalizeRun(v.lastRun),
    runRequest: normalizeRequest(v.runRequest),
    ...(Array.isArray(v.replacedRequests) && v.replacedRequests.length
      ? { replacedRequests: v.replacedRequests.filter((x): x is string => typeof x === 'string').slice(-200) } : {}),
    ...(Array.isArray(v.requestOutcomes) && v.requestOutcomes.length
      ? { requestOutcomes: v.requestOutcomes.filter(isObj).filter(o => typeof o.id === 'string' && ['done', 'error', 'replaced', 'refused'].includes(o.status as string))
        .map(o => ({ id: str(o.id, 200), status: o.status as RequestOutcome['status'], ...(typeof o.message === 'string' ? { message: str(o.message, 2000) } : {}) }))
        .slice(-OUTCOME_CAP) } : {}),
  };
}

/** The settings a notebook's update may change (applyConfigUpdate). */
export const STATE_RULES_CONFIG_KEYS = ['rules', 'anchorMode', 'kinds', 'pickedGenes', 'bedPath', 'tablePath', 'path', 'bedAnchor', 'makeLayers'] as const;

/** A notebook's update (BrowserClient.set_state_rules) over the config: rules, anchorMode, kinds, pickedGenes,
 *  bedPath, tablePath, path; `run` is the caller's to act on. */
export function applyConfigUpdate(cur: StateRulesConfig, u: Record<string, unknown>): StateRulesConfig {
  const next: Record<string, unknown> = { ...cur };
  for (const k of STATE_RULES_CONFIG_KEYS) if (k in u) next[k] = u[k];
  return normalizeConfig(next);
}

/** What a notebook reads back (BrowserClient.get_state_rules). */
export function configSnapshot(c: StateRulesConfig): Record<string, unknown> {
  return {
    rules: c.rules, path: c.path, anchor_mode: c.anchorMode, kinds: c.kinds, picked_genes: c.pickedGenes, bed_path: c.bedPath,
    table_path: c.tablePath, make_layers: c.makeLayers,
    last_run: c.lastRun ? { at: c.lastRun.at, mode: c.lastRun.mode, chrom: c.lastRun.chrom, start: c.lastRun.start, end: c.lastRun.end,
      datasets: c.lastRun.datasets, anchors: c.lastRun.anchors.map(a => a.id), rows: c.lastRun.table.length, engine_check: c.lastRun.engineCheck ?? null,
      request: c.lastRun.request ?? null } : null,
    run_request: c.runRequest ? { id: c.runRequest.id, status: c.runRequest.status, message: c.runRequest.message ?? null } : null,
    replaced_requests: c.replacedRequests ?? [],
    request_outcomes: (c.requestOutcomes ?? []).map(o => ({ id: o.id, status: o.status, message: o.message ?? null })),
  };
}

/** The config patch recording a request's outcome (one entry per id, the latest kept). */
export function outcomePatch(cur: StateRulesConfig, o: RequestOutcome): Partial<StateRulesConfig> {
  return { requestOutcomes: [...(cur.requestOutcomes ?? []).filter(x => x.id !== o.id), o].slice(-OUTCOME_CAP) };
}

export const REPLACED_REQUEST_MESSAGE = 'Replaced by a newer State rules run request before it finished';

/** The config patch for a request a newer one (or new settings, or a restored session) replaced before it ended:
 *  listed in replacedRequests and its outcome 'replaced'; the slot says so while it still holds that request. */
export function replacedPatch(cur: StateRulesConfig, id: string, message = REPLACED_REQUEST_MESSAGE): Partial<StateRulesConfig> {
  if (!id) return {};
  return {
    replacedRequests: [...(cur.replacedRequests ?? []).filter(x => x !== id), id].slice(-200),
    ...outcomePatch(cur, { id, status: 'replaced', message }),
    ...(cur.runRequest?.id === id ? { runRequest: { id, status: 'error' as const, message, at: Date.now() } } : {}),
  };
}

/** Whether a request's slot status is still open (asked for or running). */
export function requestOpen(r: StateRunRequest | null | undefined): boolean {
  return !!r && !!r.id && (r.status === 'pending' || r.status === 'running');
}

// A run asked for by a notebook (set_state_rules(run=True)): the bridge opens the tab, which runs it when shown (now,
// or when it mounts). A request older than PENDING_RUN_TTL_MS is dropped, never run later against other settings.
export const PENDING_RUN_TTL_MS = 120_000;
/** Why a notebook's run request cannot run here: State rules is a tab of the 3.2 hub workspace. */
export const STATE_RULES_CLASSIC_REFUSAL = 'State rules runs in the 3.2 hub workspace, which is off in this browser (classic hub): '
  + 'turn the hub workspace on, or label from Python with label_states() (the same engine on the server).';
let pendingRun: { id: string; at: number } | null = null;
const runListeners = new Set<() => void>();
// The latest State rules run (module-wide; one tab per page): a run started (beginStateRun) or a request queued
// (requestStateRulesRun, even while the tab is unmounted) makes every earlier run stale: it never publishes.
let stateRunSeq = 0;
let lastStarted = 0;
/** A run starts: ``stale()`` once anything newer was asked for (it never publishes); ``superseded()`` once a newer
 *  run actually started (that run owns the tab's busy state; a run made stale by a restore with no successor still
 *  clears it, audit 63 e5). */
export function beginStateRun(): (() => boolean) & { superseded: () => boolean } {
  const mine = ++stateRunSeq;
  lastStarted = mine;
  return Object.assign(() => mine !== stateRunSeq, { superseded: () => lastStarted !== mine });
}
export function requestStateRulesRun(id = ''): void { stateRunSeq++; pendingRun = { id, at: Date.now() }; runListeners.forEach(l => l()); }
/** A restored or imported session replaced the settings: every run in flight is stale (it never publishes into the
 *  restored session) and a queued request is dropped; returns the dropped request's id ('' anonymous), or null. */
export function invalidateStateRuns(): string | null {
  stateRunSeq++;
  const p = pendingRun;
  pendingRun = null;
  return p ? p.id : null;
}
/** The pending request (its id; '' for an anonymous one), or null; taking it clears it. */
export function takeStateRulesRunRequest(): string | null {
  const p = pendingRun;
  pendingRun = null;
  return p && Date.now() - p.at <= PENDING_RUN_TTL_MS ? p.id : null;
}
/** The pending request without taking it (its id; '' for an anonymous one), or null. */
export function peekStateRulesRunRequest(): string | null {
  return pendingRun && Date.now() - pendingRun.at <= PENDING_RUN_TTL_MS ? pendingRun.id : null;
}
export function takeStateRulesRun(): boolean { return takeStateRulesRunRequest() !== null; }
export function onStateRulesRun(fn: () => void): () => void { runListeners.add(fn); return () => { runListeners.delete(fn); }; }

/** The read filters a State rules run reads with: the ones its input request carries (Min footprints, signal filters,
 *  duplicates / QC-fail, footprint quality, spanning), as one comparable string. */
export function stateRunReadFilters(): string {
  return signalFilterUrl('/api/state_rules/input');
}
