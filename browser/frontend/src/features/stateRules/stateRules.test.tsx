/**
 * State rules (HUB_32 P5b): the engine's tests one by one, the normaliser's defaults, the session config round trip
 * through the store, the Transcription panel migration, the hub provider (hits carry a self-contained stateSpec),
 * the tab's registration (find, order 40, flag-only, meta-locus refusal, a parity row) and the tab's render.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { serializeState } from '../../stores/historySlice';
import { normalizeRuleSet, ILLUSTRATIVE_RULES, newState, DEFAULT_STATE } from './schema';
import { evaluateRead, labelReads, stateTable, jointStates, precomputedEvaluation, precomputedRules, statesTsv, type StateAnchor, type StateRead } from './engine';
import { anchorsFromGenes, parseAnchorTable } from './anchors';
import { DEFAULT_CONFIG, applyConfigUpdate, configSnapshot, normalizeConfig, type StateRun } from './config';
import { migrateTranscriptionPanel } from './migration';
import { closureRules, stateRuleSets, STATE_TYPE } from './provider';
import { registerStateRules, STATE_RULES_META_REFUSAL } from './register';
import { getHubTab, hubTabRefusal, resolveHubTab } from '../hub/tabRegistry';
import { HUB_PARITY } from '../hub/hubParity';
import { StateRulesTab } from './StateRulesTab';
import { applyParitySettings, hubSnapshot } from '../../hooks/jupyterParityBridge';
import { stateRunReadFilters, takeStateRulesRun } from './config';
import { describeState } from './StateRulesTab';

const P = 1000;
const plus: StateAnchor = { id: 'a', kind: 'tss', chrom: 'c', pos: P, strand: '+', label: 'A TSS' };
const minus: StateAnchor = { ...plus, id: 'm', strand: '-' };
const read = (calls: StateRead['calls'], start = 0, end = 5000, id = 'r'): StateRead => ({ dataset: 'd', id, start, end, calls });
const one = (state: Record<string, unknown>) => normalizeRuleSet({ states: [{ id: 's', ...state }] });

describe('engine', () => {
  it('overlap, span and centre tests on the anchor strand; half-open windows', () => {
    const r = read({ tf: [[P - 10, P + 10]] });
    expect(evaluateRead(r, plus, one({ window: { from: 9, to: 20 } })).states.s).toBe('1');
    expect(evaluateRead(r, plus, one({ window: { from: 10, to: 20 } })).states.s).toBe('0');   // [P-10, P+10) ends before +10
    expect(evaluateRead(r, plus, one({ window: { from: -6, to: 6 }, test: 'span' })).states.s).toBe('1');
    expect(evaluateRead(r, plus, one({ window: { from: -20, to: 5 }, test: 'span' })).states.s).toBe('0');
    expect(evaluateRead(r, plus, one({ window: { from: 0, to: 1 }, test: 'centre' })).states.s).toBe('1');   // centre 0
    // On '-' [P-10, P+10) is [-9, 11) relative: centre 1.
    expect(evaluateRead(r, minus, one({ window: { from: 1, to: 2 }, test: 'centre' })).states.s).toBe('1');
    expect(evaluateRead(r, minus, one({ window: { from: 0, to: 1 }, test: 'centre' })).states.s).toBe('0');
  });

  it('size range and layers (Labeling semantics: msp and fire are one layer; empty = any footprint layer)', () => {
    const r = read({ tf: [[P, P + 30]], nuc: [[P - 200, P - 50]], msp: [[P - 40, P]] });
    expect(evaluateRead(r, plus, one({ sizeMin: 31, window: { from: 0, to: 10 } })).states.s).toBe('0');
    expect(evaluateRead(r, plus, one({ sizeMax: 30, window: { from: 0, to: 10 } })).states.s).toBe('1');
    expect(evaluateRead(r, plus, one({ targetLayers: ['fire'], window: { from: -10, to: 0 } })).states.s).toBe('1');
    expect(evaluateRead(r, plus, one({ targetLayers: [], window: { from: -10, to: 0 } })).states.s).toBe('0');   // msp is not a footprint
    expect(evaluateRead(r, plus, one({ targetLayers: [], window: { from: -100, to: -60 } })).states.s).toBe('1');
  });

  it('negate, minCalls, density, required span, coverage and dependencies', () => {
    const r = read({ tf: [[P + 100, P + 110], [P + 300, P + 310], [P + 500, P + 510]] }, P - 600, P + 1100);
    expect(evaluateRead(r, plus, one({ window: { from: -50, to: 50 }, negate: true })).states.s).toBe('1');
    expect(evaluateRead(r, plus, one({ window: { from: 0, to: 1000 }, minCalls: 3 })).states.s).toBe('1');
    expect(evaluateRead(r, plus, one({ window: { from: 0, to: 1000 }, minCalls: 4 })).states.s).toBe('0');
    expect(evaluateRead(r, plus, one({ test: 'none', density: { from: 0, to: 1000, minPerKb: 3 } })).states.s).toBe('1');
    expect(evaluateRead(r, plus, one({ test: 'none', density: { from: 0, to: 1000, minPerKb: 3.5 } })).states.s).toBe('0');
    expect(evaluateRead(r, plus, one({ test: 'none', density: { from: 0, to: 1000, minPerKb: 1, maxPerKb: 2 } })).states.s).toBe('0');
    expect(evaluateRead(r, plus, one({ requireSpan: { from: -1000, to: 0 } })).states.s).toBe('.');
    expect(evaluateRead(r, plus, one({ window: { from: 1000, to: 1200 } })).states.s).toBe('.');
    expect(evaluateRead(r, plus, one({ window: { from: 1000, to: 1200 }, coverage: 'overlap' })).states.s).toBe('0');
    const dep = normalizeRuleSet({ states: [{ id: 'a', window: { from: 90, to: 120 } }, { id: 'b', window: { from: 290, to: 320 }, dependsOn: { state: 'a', value: '0' } },
      { id: 'c', window: { from: 290, to: 320 }, dependsOn: { state: 'a', value: '0' }, dependencyMiss: '.' }] });
    expect(evaluateRead(r, plus, dep).states).toEqual({ a: '1', b: '0', c: '.' });
    // The calls a layer gets: the ones that made the state hold.
    expect(evaluateRead(r, plus, one({ window: { from: 0, to: 400 } })).calls.s).toEqual([[P + 100, P + 110], [P + 300, P + 310]]);
  });

  it('table with Wilson intervals, joint states, TSV and precomputed rules', () => {
    const reads = [read({ tf: [[P, P + 20]] }, 0, 5000, 'r1'), read({}, 0, 5000, 'r2'), read({ tf: [[P, P + 20]] }, 0, 900, 'r3')];
    const anchors = [plus, { ...plus, id: 'b', pos: 3000 }];
    const rules = one({ window: { from: 0, to: 10 } });
    const input = { chrom: 'c', reads, anchors };
    const rows = labelReads(input, rules);
    const t = stateTable(rows, input, rules);
    expect(t[0]).toMatchObject({ anchor: 'a', state: 's', dataset: 'd', k: 1, n: 2, share: 0.5 });
    expect(t[0].lo!).toBeLessThan(0.5);
    expect(t[0].hi!).toBeGreaterThan(0.5);
    expect(jointStates(rows, 'a', 'b', input, rules).map(j => [j.key, j.total])).toEqual([['0|0', 1], ['1|0', 1]]);
    expect(statesTsv(t, input, rules).split('\n')[1]).toBe('a\ttss\tA TSS\tc\t1000\t+\ts\ts\td\t1\t2\t0.500000\t0.094531\t0.905469');
    const pre = precomputedRules(rules, { s: 'st_s' });
    expect(pre.states[0]).toMatchObject({ targetLayers: ['st_s'], test: 'overlap', window: { from: 0, to: 10 } });
  });

  it('an explicit required span must be covered whole, whatever the coverage mode', () => {
    // Overlap coverage only needs the read to touch the windows; requireSpan still needs the whole span.
    const rule = one({ window: { from: -10, to: 10 }, coverage: 'overlap', requireSpan: { from: -100, to: 100 } });
    const short = read({ tf: [[P - 2, P + 3]] }, P - 5, P + 5);
    expect(evaluateRead(short, plus, rule).states.s).toBe('.');
    expect(evaluateRead(short, minus, rule).states.s).toBe('.');
    expect(evaluateRead(read({ tf: [[P - 2, P + 3]] }, P - 100, P + 100), plus, rule).states.s).toBe('1');
    expect(evaluateRead(read({ tf: [[P - 2, P + 3]] }, P - 100, P + 99), plus, rule).states.s).toBe('.');
    // Without a required span, overlap coverage still accepts the short read.
    expect(evaluateRead(short, plus, one({ window: { from: -10, to: 10 }, coverage: 'overlap' })).states.s).toBe('1');
    // Read back from a precomputed layer, the required span still applies.
    const pre = precomputedRules(rule, { s: 'st_s' });
    expect(evaluateRead(read({ st_s: [[P - 2, P + 3]] }, P - 5, P + 5), plus, pre).states.s).toBe('.');
    expect(evaluateRead(read({ st_s: [[P - 2, P + 3]] }, P - 100, P + 100), plus, pre).states.s).toBe('1');
  });

  it('precomputed layers are read with each dataset\'s own names (st_<id> in one BAM, <id> in another)', () => {
    const rules = one({ window: { from: -10, to: 10 } });
    const reads: StateRead[] = [
      { dataset: 'A', id: 'a1', start: 0, end: 5000, calls: { st_s: [[P - 2, P + 3]] } },
      { dataset: 'B', id: 'b1', start: 0, end: 5000, calls: { s: [[P - 2, P + 3]] } },
    ];
    for (const order of [['A', 'B'], ['B', 'A']]) {
      const input = { chrom: 'c', reads, anchors: [plus], datasets: order, precomputed: { A: { s: 'st_s' }, B: { s: 's' } } };
      const ev = precomputedEvaluation(input, rules);
      expect(ev.precomputed).toBe(true);
      const table = stateTable(labelReads(ev.input, ev.rules), ev.input, ev.rules);
      expect(Object.fromEntries(table.map(r => [r.dataset, `${r.k}/${r.n}`]))).toEqual({ A: '1/1', B: '1/1' });
    }
  });

  it('normaliser defaults, new states and descriptions', () => {
    expect(normalizeRuleSet({ states: [{}] }).states[0]).toMatchObject({ id: 'state_1', ...DEFAULT_STATE });
    expect(newState(ILLUSTRATIVE_RULES).id).toBe('state_4');
    expect(ILLUSTRATIVE_RULES.name).toMatch(/illustrative/i);
    expect(describeState(ILLUSTRATIVE_RULES.states[2], ILLUSTRATIVE_RULES)).toContain('per kb in 250..1250');
  });

  it('anchors: TSS/TES of genes on both strands, BED centre', () => {
    const a = anchorsFromGenes([{ name: 'G', chrom: 'c', start: 100, end: 200, strand: '-' }], ['tss', 'tes']);
    expect(a.map(x => [x.kind, x.pos])).toEqual([['tes', 100], ['tss', 199]]);
    expect(parseAnchorTable('c\t10\t21\tx\t0\t+')[0].pos).toBe(15);
  });
});

describe('config, sessions and migration', () => {
  const run: StateRun = { at: 1, mode: 'rules', chrom: 'c', start: 0, end: 5000, datasets: ['d'], anchors: [plus], rules: one({}), readCount: 3, truncated: {},
    table: [{ anchor: 'a', state: 's', dataset: 'd', k: 1, n: 2, share: 0.5, lo: 0.1, hi: 0.9 }] };

  it('normalises junk and round-trips through the store and a session', () => {
    expect(normalizeConfig(null)).toEqual(DEFAULT_CONFIG);
    expect(normalizeConfig({ anchorMode: 'x', kinds: ['tes', 'tes', 'q'] })).toMatchObject({ anchorMode: 'genes', kinds: ['tes'] });
    registerStateRules();
    const cfg = normalizeConfig({ ...DEFAULT_CONFIG, anchorMode: 'picked', pickedGenes: ['G1'], kinds: ['tss', 'tes'], path: 'r.json', lastRun: run });
    act(() => useBrowserStore.getState().setStateRules(cfg));
    const saved = JSON.parse(JSON.stringify(serializeState(useBrowserStore.getState())));
    expect(saved.stateRules.pickedGenes).toEqual(['G1']);
    expect(normalizeConfig(saved.stateRules)).toEqual(cfg);
    expect(configSnapshot(cfg)).toMatchObject({ anchor_mode: 'picked', picked_genes: ['G1'], last_run: { rows: 1, mode: 'rules' } });
    expect(applyConfigUpdate(cfg, { anchorMode: 'bed', bedPath: 'x.bed', run: true })).toMatchObject({ anchorMode: 'bed', bedPath: 'x.bed', pickedGenes: ['G1'] });
  });

  it('migrates the Transcription panel: its gene becomes a picked TSS anchor; its own states are only counted', () => {
    const m = migrateTranscriptionPanel({ relativeGene: { id: 'X1', name: 'GENEX' }, relativeTSS: 5, transcriptionStateFilters: { a: true, b: false, c: 3, c_max: 9 }, panelOpen: true });
    expect(m.config).toMatchObject({ anchorMode: 'picked', pickedGenes: ['GENEX'], kinds: ['tss'] });
    expect(m.open).toBe(true);
    expect(m.notes.join(' ')).toMatch(/2 Transcription state filters were not carried over/);
    expect(migrateTranscriptionPanel(null).open).toBe(false);
    expect(migrateTranscriptionPanel({ panelOpen: false }).config.anchorMode).toBe('genes');
  });

  it('the Transcription panel is removed (3.2 P8): no rail tile, no ⌘K item; every opener opens Find › State rules; the escape hatch keeps it', async () => {
    await import('../../plugins/builtinPanels');
    const { getGroupedAnalysisPanels, retiredPanelPaletteHidden } = await import('../../plugins/registry');
    const { buildPaletteItems } = await import('../../utils/commandPaletteItems');
    const { setHubWorkspaceEnabled } = await import('../plots/hubWorkspaceFlag');
    registerStateRules();
    const tiles = () => getGroupedAnalysisPanels().flatMap(g => g.plugins.map(p => p.contentType));
    const palette = () => buildPaletteItems(() => {}).map(i => i.id);
    useBrowserStore.setState({ panels: [], featureHub: { ...useBrowserStore.getState().featureHub, ui: {} } } as never);
    expect(tiles()).not.toContain('transcription-state');
    expect(palette()).not.toContain('panel:transcription-state');
    expect(retiredPanelPaletteHidden('transcription-state')).toBe(true);
    useBrowserStore.getState().openAnalysisPanel('transcription-state' as never);
    const types = () => useBrowserStore.getState().panels.map(p => p.contentType);
    expect(types()).toContain('feature-hub');
    expect(types()).not.toContain('transcription-state');
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('state-rules');
    // The 3.2.x escape hatch (hub workspace off): the 3.1 Transcription panel, its tile and its ⌘K item.
    setHubWorkspaceEnabled(false, false);
    try {
      useBrowserStore.setState({ panels: [] } as never);
      expect(tiles()).toContain('transcription-state');
      expect(palette()).toContain('panel:transcription-state');
      useBrowserStore.getState().openAnalysisPanel('transcription-state' as never);
      expect(types()).toEqual(['transcription-state']);
    } finally { setHubWorkspaceEnabled(true, false); useBrowserStore.setState({ panels: [] } as never); }
  });

  it('the provider gives one set per anchor with a self-contained stateSpec per state', () => {
    const rules = normalizeRuleSet({ states: [{ id: 'a' }, { id: 'b', dependsOn: { state: 'a' } }, { id: 'c' }] });
    expect(closureRules(rules, 'b').states.map(s => s.id)).toEqual(['a', 'b']);
    const s = { ...useBrowserStore.getState(), stateRules: { ...DEFAULT_CONFIG, lastRun: { ...run, rules: one({ window: { from: -20, to: 20 } }) } } };
    const sets = stateRuleSets(s as never, { chrom: 'c', start: 0, end: 5000 });
    expect(sets).toHaveLength(1);
    expect(sets[0].type.typeId).toBe(STATE_TYPE.typeId);
    const hit = (sets[0].source as { hits: Array<Record<string, any>> }).hits[0];
    expect(hit).toMatchObject({ hitId: 'state:a:s', start: P - 20, end: P + 20, values: { 'ds:d': { share: { v: 0.5, lo: 0.1, hi: 0.9, n: 2 } } } });
    expect(hit.stateSpec).toMatchObject({ kind: 'state-rule', state: 's', anchor: plus });
    expect(stateRuleSets(s as never, { chrom: 'c', start: 2000, end: 3000 })).toHaveLength(0);
  });
});

describe('the tab', () => {
  it('registers in Find at order 40, shows only with the flag on, refuses the meta-locus, and has a parity row', () => {
    registerStateRules();
    const def = getHubTab('state-rules')!;
    expect(def).toMatchObject({ section: 'find', order: 40, label: 'State rules', colour: '#8a5a00' });
    expect(def.classic).toBeUndefined();
    expect(resolveHubTab('state-rules', { flag: false })).not.toBe('state-rules');
    expect(resolveHubTab('state-rules', { flag: true })).toBe('state-rules');
    expect(hubTabRefusal(def, true)).toBe(STATE_RULES_META_REFUSAL);
    expect(HUB_PARITY['state-rules'].methods).toEqual(expect.arrayContaining(['label_states', 'get_read_states', 'quantify_states', 'get_state_rules', 'set_state_rules']));
  });

  it('a run read with other read filters than the view now says so (3.2: analyses follow the read filters)', () => {
    registerStateRules();
    useBrowserStore.setState({ minFootprints: 5 } as never);
    const run: StateRun = { at: 1, mode: 'rules', chrom: 'c', start: 0, end: 5000, datasets: ['d'], anchors: [], rules: normalizeRuleSet(ILLUSTRATIVE_RULES),
      readCount: 3, truncated: {}, table: [], readFilters: stateRunReadFilters() };
    expect(normalizeConfig({ ...DEFAULT_CONFIG, lastRun: run }).lastRun?.readFilters).toBe(run.readFilters);
    act(() => useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG, lastRun: run }));
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    const note = () => host.querySelector('[data-testid="sr-other-read-filters"]');
    expect(note()).toBeNull();
    act(() => useBrowserStore.getState().setMinFootprints(10));
    expect(note()?.textContent).toContain('Run again');
    act(() => useBrowserStore.getState().setMinFootprints(5));
    expect(note()).toBeNull();
    act(() => root.unmount());
    host.remove();
  });

  it('renders the anchors, the rule set and the editor; adds and duplicates states', () => {
    registerStateRules();
    act(() => useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG }));
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    const q = (id: string) => [...host.querySelectorAll<HTMLElement>(`[data-testid="${id}"]`)];
    const click = (el: HTMLElement) => act(() => { el.click(); });
    expect(q('sr-state-row')).toHaveLength(3);
    click(q('sr-state-edit')[0]);
    expect(q('sr-editor')).toHaveLength(1);
    const from = q('sr-edit-from')[0] as HTMLInputElement;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(from, '-80');
      from.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(useBrowserStore.getState().stateRules.rules.states[0].window.from).toBe(-80);
    click(q('sr-state-duplicate')[1]);
    click(q('sr-add-state')[0]);
    expect(useBrowserStore.getState().stateRules.rules.states.map(s => s.id)).toEqual(['promoter_bound', 'nf_promoter', 'body_footprint', 'nf_promoter_copy', 'state_5']);
    click(q('sr-anchor-mode-bed')[0]);
    expect(q('sr-bed-path')).toHaveLength(1);
    expect(q('sr-run')).toHaveLength(1);
    act(() => root.unmount());
    host.remove();
  });

  it('a notebook sets the tab (set_state_rules) and reads it back (get_state_rules); run opens the tab and asks for a run', () => {
    registerStateRules();
    act(() => useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG }));
    applyParitySettings({ state_rules: { anchorMode: 'table', tablePath: 'genes.tsv', kinds: ['tes'], rules: { name: 'Mine', states: [{ id: 'x' }] }, run: true } } as never);
    const cfg = useBrowserStore.getState().stateRules;
    expect(cfg).toMatchObject({ anchorMode: 'table', tablePath: 'genes.tsv', kinds: ['tes'] });
    expect(cfg.rules.states.map(s => s.id)).toEqual(['x']);
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('state-rules');
    expect(takeStateRulesRun()).toBe(true);
    expect(takeStateRulesRun()).toBe(false);
    expect((hubSnapshot().state_rules as Record<string, unknown>)).toMatchObject({ anchor_mode: 'table', table_path: 'genes.tsv' });
  });
});
