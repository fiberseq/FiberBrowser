/**
 * Audit 63 (FB 3.2) State rules fixes in the browser: C-7 states a layer cannot carry read from the rules (engine.ts
 * twin), C-8 a hit carries its run's evaluation mode, C-9 a rerun replaces a selected hit's old definition, C-19 the
 * provider follows the run and the joint card reads only its own run's input, C-21 a notebook run request opens the
 * tab or is refused, and is answered.
 */
import '../testSetup';
import { act } from 'react';
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { normalizeRuleSet } from './schema';
import { labelReads, layerlessState, precomputedEvaluation, type StateAnchor } from './engine';
import { configSnapshot, DEFAULT_CONFIG, normalizeConfig, takeStateRulesRunRequest, STATE_RULES_CLASSIC_REFUSAL, type StateRun } from './config';
import { reconcileStateSelection, stateHit, stateHitId, stateSetId, subscribeStateRuns } from './provider';
import { registerStateRules } from './register';
import { applyParitySettings } from '../../hooks/jupyterParityBridge';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { stateRunInputFor } from './StateRulesTab';

const plus: StateAnchor = { id: 'a', kind: 'tss', chrom: 'c', pos: 1000, strand: '+', label: 'A' };
const mkRun = (rules: ReturnType<typeof normalizeRuleSet>, at = 1, mode: StateRun['mode'] = 'rules'): StateRun => ({
  at, mode, chrom: 'c', start: 0, end: 5000, datasets: ['d'], anchors: [plus], rules, readCount: 1, truncated: {},
  table: [{ anchor: 'a', state: 's', dataset: 'd', k: 1, n: 2, share: 0.5, lo: 0.1, hi: 0.9 }] });

describe('audit 63 State rules', () => {
  it('C-7: a two-call state is read from the rules, not the merged layer', () => {
    const rules = normalizeRuleSet({ states: [{ id: 's', targetLayers: ['tf'], window: { from: -50, to: 50 }, test: 'centre', minCalls: 2 }] });
    expect(layerlessState(rules.states[0])).toBe(true);
    const anchors = [{ ...plus, id: 'a100', pos: 100 }, { ...plus, id: 'a150', pos: 150 }];
    const input = { chrom: 'c', anchors, datasets: ['d'], precomputed: { d: {} },
      reads: [{ dataset: 'd', id: 'r', start: 0, end: 1000, calls: { tf: [[65, 75], [125, 135]], st_s: [[65, 75], [125, 135]] } }] };
    const ev = precomputedEvaluation(input as never, rules);
    expect(ev.precomputed).toBe(true);
    expect(Object.fromEntries(labelReads(ev.input, ev.rules).map(r => [r.anchor, r.states.s]))).toEqual({ a100: '1', a150: '0' });
  });

  it('C-8: a state hit carries its run\'s mode', () => {
    const rules = normalizeRuleSet({ states: [{ id: 's' }] });
    expect(stateHit(mkRun(rules, 1, 'precomputed'), plus, rules.states[0]).stateSpec).toMatchObject({ mode: 'precomputed' });
  });

  it("a state hit's replay leaves out the reads its run hid (merge audit 63 Codex r1 #4)", () => {
    const rules = normalizeRuleSet({ states: [{ id: 's' }] });
    const run = { ...mkRun(rules, 1, 'rules'), start: 0, end: 1000, hiddenReads: { d: ['r1'] } };
    expect((stateHit(run as never, plus, rules.states[0]).stateSpec as { run: unknown }).run).toMatchObject({ hidden_reads: { d: ['r1'] } });
    // Through the store, as the tab keeps it (and a restored session): normalizeConfig keeps the run's hidden reads (r2 #1).
    const kept = normalizeConfig({ ...DEFAULT_CONFIG, lastRun: JSON.parse(JSON.stringify(run)) }).lastRun!;
    expect(kept.hiddenReads).toEqual({ d: ['r1'] });
    expect((stateHit(kept, plus, rules.states[0]).stateSpec as { run: unknown }).run).toMatchObject({ hidden_reads: { d: ['r1'] } });
    expect(normalizeConfig({ ...DEFAULT_CONFIG, lastRun: { ...JSON.parse(JSON.stringify(run)), hiddenReads: { d: [1] } } }).lastRun!.hiddenReads).toBeUndefined();
    const bare = { ...mkRun(rules, 1, 'rules'), start: 0, end: 1000 };
    expect((stateHit(bare as never, plus, rules.states[0]).stateSpec as { run: Record<string, unknown> }).run.hidden_reads).toBeUndefined();
  });

  it('C-9: a rerun with an edited rule replaces the selected hit\'s definition; others stay', () => {
    const old = normalizeRuleSet({ states: [{ id: 's', targetLayers: ['tf'] }] });
    const edited = normalizeRuleSet({ states: [{ id: 's', targetLayers: ['nuc'] }] });
    const entry = (run: StateRun) => (a: StateAnchor, s: typeof old.states[0]) => {
      const h = stateHit(run, a, s);
      return { setId: h.setId, hitId: h.hitId, stateSpec: h.stateSpec as Record<string, unknown> };
    };
    const selected = [entry(mkRun(old))(plus, old.states[0]), { setId: 'other', hitId: 'x' }];
    const next = reconcileStateSelection(selected, mkRun(edited, 2), entry(mkRun(edited, 2)));
    expect(((next[0].stateSpec as any).rules.states[0].targetLayers)).toEqual(['nuc']);
    expect(next[1]).toBe(selected[1]);
    expect(next[0].hitId).toBe(stateHitId('a', 's'));
    expect(next[0].setId).toBe(stateSetId('a'));
    expect(reconcileStateSelection(next, mkRun(edited, 3), entry(mkRun(edited, 3)))).toBe(next);   // unchanged: same array
  });

  it('C-19: the provider is told when a run (even one without layers) replaces the last; the joint input is run-scoped', () => {
    registerStateRules();
    let calls = 0;
    const off = subscribeStateRuns(() => { calls++; });
    act(() => useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG, lastRun: mkRun(normalizeRuleSet({ states: [{ id: 's' }] }), 7) }));
    expect(calls).toBe(1);
    act(() => useBrowserStore.getState().setStateRules({ editing: null }));
    expect(calls).toBe(1);
    off();
    expect(stateRunInputFor(7)).toBeNull();   // a restored or imported run has no input here: no recount against another's
  });

  it('C-21: a run request opens the tab and is answered; with the classic hub it is refused with a reason', () => {
    registerStateRules();
    act(() => useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG }));
    setHubWorkspaceEnabled(true, false);
    applyParitySettings({ state_rules: { run: 'py-1' } } as never);
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('state-rules');
    expect(configSnapshot(useBrowserStore.getState().stateRules).run_request).toMatchObject({ id: 'py-1', status: 'pending' });
    expect(takeStateRulesRunRequest()).toBe('py-1');
    expect(takeStateRulesRunRequest()).toBeNull();
    setHubWorkspaceEnabled(false, false);
    applyParitySettings({ state_rules: { run: 'py-2' } } as never);
    expect(takeStateRulesRunRequest()).toBeNull();
    expect(configSnapshot(useBrowserStore.getState().stateRules).run_request).toMatchObject({ id: 'py-2', status: 'refused', message: STATE_RULES_CLASSIC_REFUSAL });
    setHubWorkspaceEnabled(true, false);
  });
});
