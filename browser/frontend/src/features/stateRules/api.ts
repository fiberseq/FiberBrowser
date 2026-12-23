/** The State rules endpoints (routers/state_rules.py). */
import { fetchJson } from '../../api/sharedFetch';
import type { StateAnchor, StateInput, StateTableRow, JointRow } from './engine';
import type { StateRuleSet } from './schema';

const post = <T,>(path: string, body: unknown, signal?: AbortSignal) => fetchJson<T>(path, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
});

export interface InputReply extends StateInput {
  start: number; end: number; datasets: string[]; truncated: Record<string, number>; precomputed: Record<string, Record<string, string>>;
  /** Records left out per dataset: a call the region cut that no labelling can read whole (audit 63 e6). */
  /** Reads evaluated on a call the region cut (their source keeps no whole span; audit 63 e8). */
  clipped?: Record<string, number>;
}
export interface LabelReply {
  table: StateTableRow[]; tsv: string; mode: 'rules' | 'precomputed'; precomputed: Record<string, Record<string, string>>;
  datasets: string[]; layers: Record<string, string[]>; truncated: Record<string, number>; joint?: JointRow[];
}
export interface Scope { rules: StateRuleSet; anchors: StateAnchor[]; dataset_ids?: string[]; chrom?: string; /** The view (Spanning reads only spans it). */ view?: [number, number];
  /** Reads hidden with Hide read, {dataset: [read ids]}: left out of the run as the read track leaves them out. */
  hidden_reads?: Record<string, string[]>;
  /** The reads the panels show when they restrict them (Keep only, focus), {dataset: [read ids]}; absent: every read. */
  read_ids?: Record<string, string[]> }

/** `query`: the read filters captured when a run started (``?min_footprints=…&…``, signalFilterUrl's): both requests
 *  of one run carry exactly it, so a filter change while the run is in flight never mixes populations (audit 63
 *  C-10; sharedFetch adds only what the URL does not already say). */
export const fetchStateInput = (scope: Scope, signal?: AbortSignal, query = '') => post<InputReply>(`/api/state_rules/input${query}`, scope, signal);
export const labelStates = (scope: Scope & { layers?: boolean; joint?: [string, string] }, signal?: AbortSignal, query = '') =>
  post<LabelReply>(`/api/state_rules/label${query}`, scope, signal);
export const loadRuleFile = (path: string) => post<{ path: string; rules: StateRuleSet }>('/api/state_rules/load', { path });
export const saveRuleFile = (path: string, rules: StateRuleSet) => post<{ path: string; rules: StateRuleSet }>('/api/state_rules/save', { path, rules });
export const anchorsFromFile = (path: string, bedAnchor: 'centre' | 'start') =>
  post<{ anchors: StateAnchor[] }>('/api/state_rules/anchors', { path, bed_anchor: bedAnchor });
export const clearStateLayers = () => post<{ removed: string[]; datasets: unknown[] }>('/api/state_rules/clear_layers', {});
