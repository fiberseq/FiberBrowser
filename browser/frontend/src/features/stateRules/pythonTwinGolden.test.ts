/**
 * State rules: the browser engine and its Python twin (browser/services/state_rules.py, used by the server's provider
 * states, layers, TSV and BrowserClient.label_states) give the same states, tables, joint states and TSV bytes.
 * Both compute from tests/fixtures/state_rules/input.json (synthetic reads, a plus-strand anchor and its mirror on the
 * minus strand, every kind of test, rule-set and anchor-table edge cases) and are checked against
 * tests/fixtures/state_rules/golden.json, which this test writes with FIBERBROWSER_WRITE_STATE_GOLDEN=1.
 * tests/test_state_rules_twin.py holds the Python side to the same file.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { ILLUSTRATIVE_RULES, normalizeRuleSet } from './schema';
import { jointLabel, precomputedRules, jointStates, labelReads, stateTable, statesTsv, type StateAnchor, type StateInput, type StateRead } from './engine';
import { anchorsFromGenes, parseAnchorTable, type GeneLike } from './anchors';
import { stateHit } from './provider';
import type { StateRun } from './config';

const ROOT = path.resolve(__dirname, '../../../../..');
const INPUT = path.join(ROOT, 'tests/fixtures/state_rules/input.json');
const GOLDEN = path.join(ROOT, 'tests/fixtures/state_rules/golden.json');

interface Fixture {
  chrom: string; reads: StateRead[]; mirrored: StateRead[]; anchors_plus: StateAnchor[]; anchors_minus: StateAnchor[]; datasets: string[];
  rule_sets: Record<string, unknown>; normaliser_cases: unknown[]; anchor_tables: Array<{ name: string; text: string; opts: { bedAnchor?: 'centre' | 'start' } }>;
  genes: GeneLike[]; joint: Array<[string, string]>;
  /** Records that share a molecule (audit 63 C-4): folded as the hub folds them. */
  folded?: StateRead[];
}
const fx = JSON.parse(fs.readFileSync(INPUT, 'utf8')) as Fixture;
const clean = <T>(v: T): T => JSON.parse(JSON.stringify(v)) as T;

function compute() {
  const cases: Record<string, unknown> = {};
  for (const [name, raw] of Object.entries(fx.rule_sets)) {
    const rules = normalizeRuleSet(raw);
    const input: StateInput = { chrom: fx.chrom, reads: [...fx.reads, ...fx.mirrored, ...(fx.folded ?? [])], anchors: [...fx.anchors_plus, ...fx.anchors_minus], datasets: fx.datasets };
    const rows = labelReads(input, rules);
    const table = stateTable(rows, input, rules);
    const joint = fx.joint.map(([a, b]) => jointStates(rows, a, b, input, rules));
    cases[name] = clean({ rules, rows, table, joint, jointLabels: joint.map(j => j.map(r => [jointLabel(r.a, rules), jointLabel(r.b, rules)])), tsv: statesTsv(table, input, rules) });
  }
  return {
    cases,
    normaliser: fx.normaliser_cases.map(c => clean(normalizeRuleSet(c))),
    anchorTables: Object.fromEntries(fx.anchor_tables.map(t => [t.name, clean(parseAnchorTable(t.text, t.opts))])),
    illustrative: clean(ILLUSTRATIVE_RULES),
    precomputed: clean(precomputedRules(normalizeRuleSet(fx.rule_sets.every_test), { bound: 'custom_layer', span_one: 'st_span_one' })),
    genes: { tss: clean(anchorsFromGenes(fx.genes)), both: clean(anchorsFromGenes(fx.genes, ['tss', 'tes', 'site'])) },
    // A selected state hit's spec exactly as the browser makes it (tests/test_audit63_state_fold.py replays it).
    hitSpec: (() => {
      const rules = normalizeRuleSet(fx.rule_sets.every_test);
      const run: StateRun = { at: 0, mode: 'rules', chrom: fx.chrom, start: 9000, end: 13000, datasets: fx.datasets,
        anchors: fx.anchors_plus, table: [], rules, readCount: 0, truncated: {}, sourceRules: rules, view: [9500, 11500] };
      return clean((stateHit(run, fx.anchors_plus[0], rules.states.find(x => x.id === 'free')!) as { stateSpec: unknown }).stateSpec);
    })(),
  };
}

describe('State rules: the browser engine and its Python twin share a golden', () => {
  it('computes every case and matches the golden (or writes it)', () => {
    const out = compute();
    if (process.env.FIBERBROWSER_WRITE_STATE_GOLDEN) {
      fs.writeFileSync(GOLDEN, JSON.stringify(out, null, 1) + '\n');
      return;
    }
    const golden = JSON.parse(fs.readFileSync(GOLDEN, 'utf8')) as ReturnType<typeof compute>;
    for (const name of Object.keys(golden.cases)) expect((out.cases as Record<string, unknown>)[name], name).toEqual((golden.cases as Record<string, unknown>)[name]);
    expect(Object.keys(out.cases).sort()).toEqual(Object.keys(golden.cases).sort());
    expect(out.normaliser).toEqual(golden.normaliser);
    expect(out.anchorTables).toEqual(golden.anchorTables);
    expect(out.genes).toEqual(golden.genes);
    expect(out.illustrative).toEqual(golden.illustrative);
    expect(out.precomputed).toEqual(golden.precomputed);
    expect(out.hitSpec).toEqual(golden.hitSpec);
  });

  it('the table and joint states never depend on record order (folded molecules included; audit 63 o1)', () => {
    for (const raw of Object.values(fx.rule_sets)) {
      const rules = normalizeRuleSet(raw);
      const reads = [...fx.reads, ...fx.mirrored, ...(fx.folded ?? [])];
      const run = (rs: StateRead[]) => {
        const input: StateInput = { chrom: fx.chrom, reads: rs, anchors: [...fx.anchors_plus, ...fx.anchors_minus], datasets: fx.datasets };
        const rows = labelReads(input, rules);
        const sortJ = (j: ReturnType<typeof jointStates>) => j.map(r => [r.key, r.total, r.perDataset]).sort((x, y) => String(x[0]).localeCompare(String(y[0])));
        return { table: stateTable(rows, input, rules), joint: fx.joint.map(([a, b]) => sortJ(jointStates(rows, a, b, input, rules))) };
      };
      expect(run([...reads].reverse())).toEqual(run(reads));
    }
  });

  it('a minus-strand anchor with mirrored reads gives the plus-strand states, and the golden is not vacuous', () => {
    const rules = normalizeRuleSet(fx.rule_sets.every_test);
    const plus = labelReads({ chrom: fx.chrom, reads: fx.reads, anchors: [fx.anchors_plus[0]] }, rules);
    const minus = labelReads({ chrom: fx.chrom, reads: fx.mirrored, anchors: fx.anchors_minus }, rules);
    expect(minus.map(r => [r.read.replace(/m$/, ''), r.states])).toEqual(plus.map(r => [r.read, r.states]));
    expect(plus.length).toBeGreaterThan(20);
    // Every value of every enabled state occurs, so each branch is pinned.
    for (const s of rules.states.filter(x => x.enabled)) {
      const values = new Set(plus.map(r => r.states[s.id]));
      expect([...values].sort(), s.id).toEqual(s.id === 'dense_bound' || s.id === 'not_dense' ? expect.arrayContaining(['.', '0']) : expect.arrayContaining(['0', '1']));
    }
  });
});
