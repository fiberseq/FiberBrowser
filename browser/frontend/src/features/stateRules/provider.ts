/**
 * State rules' feature sets (hub provider `state-rules`): one set per anchor of the last run, one hit per state, with
 * per-dataset shares (Wilson lower bound). Each hit's `stateSpec` (kind `state-rule`) carries the rule set (the state
 * and the states it depends on), the anchor and the state, so its per-read states come from the server's engine
 * (/api/features/states → services/state_rules_runtime.hub_states) without any memory of the run: Combinations,
 * Associate, Differential and the toolbar's Cluster / Sort / Filter use them like any hub hit.
 */
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { registerHubProvider, type HubView } from '../hub/hubState';
import { datasetGroups, dsKey, overlapsView } from '../hub/providers';
import type { FeatureHit, FeatureSet, FeatureTypeDecl, HitValue } from '../hub/types';
import { neededWindow, toRef, type StateAnchor } from './engine';
import type { StateRun } from './config';
import type { StateRule, StateRuleSet } from './schema';

export const STATE_TYPE: FeatureTypeDecl = {
  typeId: 'state.rule', module: 'browser:state-rules', label: 'Read state', plural: 'Read states', provides: ['hit', 'state'],
  anchor: 'centre', zeroWidth: false,
  scores: [{ name: 'share', label: 'Share of reads', kind: 'fraction', better: 'high', perGroup: true }],
  stateRule: '1: the read is in the state at this anchor; 0: evaluated, not in it; .: the read does not cover what the state reads',
  roles: { prevalence: 'share' },
};

export const stateSetId = (anchorId: string) => `browser:state-rules:${anchorId}`;
export const stateHitId = (anchorId: string, stateId: string) => `state:${anchorId}:${stateId}`;

/** The rule set a hit needs: its state and the states it depends on, in order. */
export function closureRules(rules: StateRuleSet, stateId: string): StateRuleSet {
  const keep = new Set<string>();
  let cur: StateRule | undefined = rules.states.find(s => s.id === stateId);
  while (cur && !keep.has(cur.id)) {
    keep.add(cur.id);
    const dep = cur.dependsOn?.state;
    cur = dep ? rules.states.find(s => s.id === dep) : undefined;
  }
  return { ...rules, states: rules.states.filter(s => keep.has(s.id)) };
}

export function stateHit(run: StateRun, anchor: StateAnchor, state: StateRule): FeatureHit {
  const [start, end] = toRef(neededWindow(state), anchor);
  const values: Record<string, Record<string, HitValue>> = {};
  let k = 0, n = 0;
  for (const r of run.table) {
    if (r.anchor !== anchor.id || r.state !== state.id) continue;
    k += r.k; n += r.n;
    if (r.n) values[dsKey(r.dataset)] = { share: { v: r.share, lo: r.lo, hi: r.hi, n: r.n } };
  }
  if (n) values.all = { share: { v: k / n, n } };
  return {
    hitId: stateHitId(anchor.id, state.id), setId: stateSetId(anchor.id), typeId: 'state.rule', frame: { kind: 'linear', chrom: anchor.chrom },
    chrom: anchor.chrom, start, end, anchor: anchor.pos, ...(anchor.strand !== '.' ? { strand: anchor.strand } : {}),
    label: `${state.label} @ ${anchor.label}`, scores: { share: n ? k / n : null }, values,
    // mode: the run's evaluation (rules or precomputed layers), so the hub reads every dataset as the table did (C-8).
    // run: the run's own query (region, datasets, rules as written, view), which the hub replays so a selected hit's
    // per-read states are the table's (audit 63 e2).
    stateSpec: { kind: 'state-rule', rules: closureRules(run.rules, state.id), anchor, state: state.id, mode: run.mode,
      run: { start: run.start, end: run.end, datasets: run.datasets, rules: run.sourceRules ?? run.rules, ...(run.view ? { view: run.view } : {}),
        // (the reads the run left out with Hide read: the replay leaves them out too; merge audit 63 Codex r1 #4)
        ...(run.hiddenReads ? { hidden_reads: run.hiddenReads } : {}),
        ...(run.shownReads ? { read_ids: run.shownReads } : {}) } },
    detail: { colour: state.colour, anchorKind: anchor.kind },
  } as FeatureHit;
}

/** The run's provenance names the reads evaluated on a clipped call (audit 63 e8). */
function clippedNote(clipped?: Record<string, number>): string {
  const n = Object.values(clipped ?? {}).reduce((a, b) => a + b, 0);
  return n > 0 ? ` · ${n.toLocaleString()} read${n === 1 ? '' : 's'} evaluated on a clipped call` : '';
}

export function stateRuleSets(s: BrowserState, view: HubView): FeatureSet[] {
  const run = s.stateRules?.lastRun;
  if (!run) return [];
  const states = run.rules.states.filter(x => x.enabled);
  const out: FeatureSet[] = [];
  for (const anchor of run.anchors) {
    const hits = states.map(st => stateHit(run, anchor, st)).filter(h => overlapsView(h.chrom, h.start, h.end, view));
    if (!hits.length) continue;
    out.push({ setId: stateSetId(anchor.id), typeId: 'state.rule', type: { ...STATE_TYPE, plural: `Read states · ${anchor.label}` },
      frame: { kind: 'linear', chrom: anchor.chrom }, datasets: run.datasets, groups: datasetGroups(s, run.datasets),
      coverage: { territory: 'regions', ref: `${run.chrom}:${run.start}-${run.end}` }, count: hits.length, status: 'complete',
      source: { kind: 'inline', hits },
      provenance: { producer: 'browser', module: 'state-rules', inputs: run.datasets, units: 'regions',
        summary: `State rules (${run.rules.name}) at ${anchor.label}${run.mode === 'precomputed' ? ' · precomputed layers' : ''}${clippedNote(run.clipped)}` } });
  }
  return out;
}

/** Calls `listener` when the State rules run changes (a run with layers off changes no other hub input; C-19). */
export function subscribeStateRuns(listener: () => void): () => void {
  // A run is identified by its start time (the config is renormalised on every edit, so objects always differ).
  const at = (s: BrowserState) => s.stateRules?.lastRun ? `${s.stateRules.lastRun.at}:${s.stateRules.lastRun.mode}` : '';
  return useBrowserStore.subscribe((s, prev) => { if (at(s) !== at(prev)) listener(); });
}

export function registerStateRuleProvider(): void {
  registerHubProvider({ id: 'state-rules', sets: stateRuleSets, subscribe: subscribeStateRuns });
}

/**
 * The hub selection after a run: a selected state hit whose anchor and state the run labelled again takes the new
 * run's definition (rules, mode), so an edited rule never stays selected with its old definition (audit 63 C-9).
 * Selected hits the run did not label keep their own (self-contained) definitions.
 */
export function reconcileStateSelection<T extends { setId: string; hitId: string; stateSpec?: Record<string, unknown> }>(
  selected: T[], run: StateRun, entryOf: (anchor: StateAnchor, state: StateRule) => T): T[] {
  let changed = false;
  const out = selected.map(h => {
    if (!h.setId.startsWith('browser:state-rules:')) return h;
    for (const anchor of run.anchors) {
      if (h.setId !== stateSetId(anchor.id)) continue;
      const st = run.rules.states.find(s => s.enabled && h.hitId === stateHitId(anchor.id, s.id));
      if (!st) continue;
      const next = entryOf(anchor, st);
      // Its definition and the datasets it is read in (a run over other panels is another population).
      const same = (x: T) => JSON.stringify([x.stateSpec, (x as { datasets?: unknown }).datasets ?? null]);
      if (same(next) === same(h)) return h;
      changed = true;
      return next;
    }
    return h;
  });
  return changed ? out : selected;
}
