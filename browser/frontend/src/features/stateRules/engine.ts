/**
 * The state rules engine (HUB_32 P5b): per read × anchor states from a rule set. Pure; mirrored line for line by
 * browser/services/state_rules.py (label_reads, state_table, joint_states, states_tsv) and pinned by the golden
 * tests/fixtures/state_rules/golden.json (pythonTwinGolden.test.ts here, tests/test_state_rules_twin.py there).
 *
 * Input (the server's builder, /api/state_rules/input, gives it for the view): reads with their covered span and
 * their calls per layer, in absolute 0-based half-open reference coordinates; anchors with a 0-based base and a strand.
 *
 * Coordinates relative to an anchor at base p: on '+' (or '.') a reference interval [s, e) is [s - p, e - p); on '-'
 * it is [p + 1 - e, p + 1 - s). The anchor base is [0, 1) on both strands, so a minus-strand anchor with mirror-image
 * calls gives the same states as its plus-strand twin.
 *
 * Each state of a read at an anchor is '1' (in the state), '0' (evaluable, not in it) or '.' (not evaluable: the read
 * does not cover what the state reads, or a dependency is '.').
 */
import type { ColorRule } from '../../types';
import { footprintMatchesRule, type RuleMatchContext } from '../../utils/ruleMatching';
import { wilsonInterval } from '../../utils/statistics';
import type { RelWindow, StateRule, StateRuleSet } from './schema';

export type Interval = [number, number];
/** ``molecule``: the molecule the record is (default its id): records sharing it are folded (labelReads). */
export interface StateRead { dataset: string; id: string; start: number; end: number; calls: Record<string, Interval[]>; molecule?: string }
export interface StateAnchor {
  id: string; kind: 'tss' | 'tes' | 'site'; chrom: string; pos: number; strand: '+' | '-' | '.'; label: string; gene?: string | null;
}
export interface StateInput { chrom: string; reads: StateRead[]; anchors: StateAnchor[]; datasets?: string[] }
export type StateValue = '1' | '0' | '.';
/** ``molecule``: the folded molecule's key when its records name one (else ``read`` is the key). */
export interface StateRow { dataset: string; read: string; anchor: string; states: Record<string, StateValue>; calls: Record<string, Interval[]>; molecule?: string }
export interface StateTableRow {
  anchor: string; state: string; dataset: string; k: number; n: number; share: number | null; lo: number | null; hi: number | null;
}

/** Layers never counted as footprints when a state targets every layer (accessibility, marks, the primary copy). */
export const NON_FOOTPRINT_LAYERS = ['footprint', 'msp', 'fire', 'm6a', 'm5c', 'deam', 'mod'];

/** Own keys only: state ids, layer names and dataset ids are user text ("constructor" is a valid id). */
const own = (o: object, k: string) => Object.prototype.hasOwnProperty.call(o, k);

const NO_CTX = {} as RuleMatchContext;

/** The Labeling matcher's rule for a state's calls (same layer targeting and size range as a colour rule). */
function callRule(s: StateRule): ColorRule {
  return { id: s.id, name: s.label, color: s.colour, sizeMin: s.sizeMin, sizeMax: s.sizeMax, targetLayers: s.targetLayers, conditions: [], enabled: true };
}

export function toRel(s: number, e: number, a: StateAnchor): Interval {
  return a.strand === '-' ? [a.pos + 1 - e, a.pos + 1 - s] : [s - a.pos, e - a.pos];
}

export function toRef(w: RelWindow, a: StateAnchor): Interval {
  return a.strand === '-' ? [a.pos + 1 - w.to, a.pos + 1 - w.from] : [a.pos + w.from, a.pos + w.to];
}

/** The windows a state reads (relative), hulled: its window (unless the test is none), density and required span. */
export function neededWindow(s: StateRule): RelWindow {
  const ws: RelWindow[] = [];
  if (s.test !== 'none') ws.push(s.window);
  if (s.density) ws.push(s.density);
  if (s.requireSpan) ws.push(s.requireSpan);
  if (!ws.length) ws.push(s.window);
  return { from: Math.min(...ws.map(w => w.from)), to: Math.max(...ws.map(w => w.to)) };
}

function inTest(test: StateRule['test'], a: number, b: number, w: RelWindow): boolean {
  if (test === 'overlap') return a < w.to && b > w.from;
  if (test === 'span') return a <= w.from && b >= w.to;
  const c = (a + b) / 2;
  return c >= w.from && c < w.to;
}

/** The read's calls a state can count (its layers, its size range), as [start, end) reference intervals, sorted. */
function candidateCalls(read: StateRead, s: StateRule, rule: ColorRule): Interval[] {
  const names = s.targetLayers.length ? Object.keys(read.calls).filter(l => s.targetLayers.includes(l)
    || (l === 'msp' && s.targetLayers.includes('fire')) || (l === 'fire' && s.targetLayers.includes('msp')))
    // Any footprint layer: never a state layer (st_<id>: a precomputed state's calls are not footprints; audit 63).
    : Object.keys(read.calls).filter(l => !NON_FOOTPRINT_LAYERS.includes(l) && !l.startsWith('st_'));
  const out: Interval[] = [];
  const seen = new Set<string>();
  for (const name of names.sort()) {
    for (const [cs, ce] of (own(read.calls, name) ? read.calls[name] : []) ?? []) {
      if (!(ce > cs) || !footprintMatchesRule(cs, ce, ce - cs, rule, NO_CTX, name)) continue;
      const key = `${cs}:${ce}`;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push([cs, ce]);
    }
  }
  return out.sort((x, y) => x[0] - y[0] || x[1] - y[1]);
}

/** One read's states at one anchor (states in rule order; a dependency is always listed above). */
export function evaluateRead(read: StateRead, anchor: StateAnchor, rules: StateRuleSet): { states: Record<string, StateValue>; calls: Record<string, Interval[]> } {
  const states: Record<string, StateValue> = {};
  const calls: Record<string, Interval[]> = {};
  for (const s of rules.states) {
    if (!s.enabled) continue;
    const [na, nb] = toRef(neededWindow(s), anchor);
    let covered = s.coverage === 'overlap' ? read.start < nb && read.end > na : read.start <= na && read.end >= nb;
    if (covered && s.requireSpan) {
      // An explicit required span is covered whole, whatever the coverage mode.
      const [ra, rb] = toRef(s.requireSpan, anchor);
      covered = read.start <= ra && read.end >= rb;
    }
    if (!covered) { states[s.id] = '.'; continue; }
    if (s.dependsOn) {
      const dv = own(states, s.dependsOn.state) ? states[s.dependsOn.state] : undefined;
      if (dv === undefined || dv === '.') { states[s.id] = '.'; continue; }
      if (dv !== s.dependsOn.value) { states[s.id] = s.dependencyMiss; continue; }
    }
    const cand = candidateCalls(read, s, callRule(s));
    let hits: Interval[] = [];
    let pass = true;
    if (s.test !== 'none') {
      hits = cand.filter(([cs, ce]) => { const [a, b] = toRel(cs, ce, anchor); return inTest(s.test, a, b, s.window); });
      pass = s.negate ? hits.length < s.minCalls : hits.length >= s.minCalls;
    }
    if (pass && s.density) {
      const d = s.density;
      const inD = cand.filter(([cs, ce]) => { const [a, b] = toRel(cs, ce, anchor); return inTest('centre', a, b, d); });
      const perKb = inD.length / ((d.to - d.from) / 1000);
      pass = perKb >= d.minPerKb && (d.maxPerKb === null || perKb <= d.maxPerKb);
      if (s.test === 'none') hits = inD;
    }
    states[s.id] = pass ? '1' : '0';
    if (pass && !s.negate && hits.length) calls[s.id] = hits;
  }
  return { states, calls };
}


/** The reference span an anchor's states read (the hull of their needed windows; the anchor base without states). */
export function anchorReach(anchor: StateAnchor, rules: StateRuleSet): Interval {
  const spans = rules.states.filter(s => s.enabled).map(s => toRef(neededWindow(s), anchor));
  if (!spans.length) return [anchor.pos, anchor.pos + 1];
  return [Math.min(...spans.map(x => x[0])), Math.max(...spans.map(x => x[1]))];
}

/** The span one state reads at an anchor: its needed window with those of the states it depends on (its closure, what
 *  a selected state hit carries), so table and hub fold the same records for it whatever other states the run has. */
export function stateReach(anchor: StateAnchor, rules: StateRuleSet, stateId: string): Interval {
  let lo = Infinity, hi = -Infinity;
  const seen = new Set<string>();
  let cur = rules.states.find(s => s.id === stateId);
  while (cur && !seen.has(cur.id)) {
    seen.add(cur.id);
    const [a, b] = toRef(neededWindow(cur), anchor);
    lo = Math.min(lo, a); hi = Math.max(hi, b);
    const dep = cur.dependsOn?.state;
    cur = dep ? rules.states.find(s => s.id === dep) : undefined;
  }
  return lo <= hi ? [lo, hi] : [anchor.pos, anchor.pos + 1];
}

/** Anchors by id, first of each (two genes sharing a TSS and strand are one anchor: one row per molecule there). */
export function uniqueAnchors(anchors: StateAnchor[]): StateAnchor[] {
  const seen = new Set<string>();
  return anchors.filter(a => (seen.has(a.id) ? false : (seen.add(a.id), true)));
}

/** A row's molecule key in its dataset (joins rows of one molecule across anchors). */
export const rowKey = (r: StateRow) => `${r.dataset}\u0001${r.molecule ?? r.read}`;

/**
 * Every molecule × anchor with an evaluable state, in anchor then read order. A molecule is a read's ``molecule``
 * (else its id) in its dataset: records that share it (a split read's pieces, two libraries' reads of one name) are
 * folded as the hub folds them (services/hub/provider_states.record_states): a state all of them give is the
 * molecule's, any disagreement is '.' (not evaluated). Only the records that reach the anchor (anchorReach) are its
 * molecule's records there, as the hub reads each anchor's own region: a piece far away never turns a state '.'.
 */
export function labelReads(input: StateInput, rules: StateRuleSet): StateRow[] {
  const rows: StateRow[] = [];
  const enabled = rules.states.filter(s => s.enabled);
  for (const anchor of uniqueAnchors(input.anchors)) {
    if (anchor.chrom !== input.chrom) continue;
    // Per state: only the records reaching that state's windows (stateReach) are the molecule's records for it.
    const reach = enabled.map(s => [s.id, stateReach(anchor, rules, s.id)] as const);
    const folded = new Map<string, { row: StateRow; seen: Set<string> }>();
    for (const read of input.reads) {
      const reached = reach.filter(([, [lo, hi]]) => read.start < hi && read.end > lo).map(([sid]) => sid);
      if (!reached.length) continue;
      const { states, calls } = evaluateRead(read, anchor, rules);
      const key = `${read.dataset}\u0001${read.molecule || read.id}`;
      let f = folded.get(key);
      if (!f) {
        const row: StateRow = { dataset: read.dataset, read: read.id, anchor: anchor.id, states: {}, calls: {} };
        if (read.molecule) row.molecule = read.molecule;
        f = { row, seen: new Set() };
        folded.set(key, f);
      }
      const { row, seen } = f;
      for (const sid of reached) {
        const v = states[sid];
        if (!seen.has(sid)) { seen.add(sid); row.states[sid] = v; } else if (row.states[sid] !== v) row.states[sid] = '.';
        if (own(calls, sid)) {
          if (!own(row.calls, sid)) row.calls[sid] = [];
          for (const iv of calls[sid]) row.calls[sid].push(iv);   // a loop: a spread overflows on huge call lists
        }
      }
    }
    for (const { row } of folded.values()) {
      // Every enabled state in rule order: one no record reached is '.'.
      row.states = Object.fromEntries(enabled.map(s => [s.id, own(row.states, s.id) ? row.states[s.id] : '.'])) as Record<string, StateValue>;
      if (!Object.values(row.states).some(v => v !== '.')) continue;
      // Calls only of the states the molecule holds (a state its records disagree on holds no call).
      row.calls = Object.fromEntries(Object.entries(row.calls).filter(([k]) => own(row.states, k) && row.states[k] === '1'));
      rows.push(row);
    }
  }
  return rows;
}

/** The datasets in order: the input's list, then any other read's, in read order. */
export function datasetOrder(input: Pick<StateInput, 'reads' | 'datasets'>): string[] {
  const out = [...(input.datasets ?? [])];
  for (const r of input.reads) if (!out.includes(r.dataset)) out.push(r.dataset);
  return out;
}

const round6 = (x: number) => Math.floor(x * 1e6 + 0.5) / 1e6;

/** Anchor × state × dataset: reads in the state (k) of the evaluable ones (n), the share and its Wilson 95% interval. */
export function stateTable(rows: StateRow[], input: StateInput, rules: StateRuleSet): StateTableRow[] {
  const out: StateTableRow[] = [];
  const datasets = datasetOrder(input);
  const counts = new Map<string, [number, number]>();
  for (const r of rows) {
    for (const [sid, v] of Object.entries(r.states)) {
      if (v === '.') continue;
      const key = `${r.anchor}\u0001${sid}\u0001${r.dataset}`;
      const c = counts.get(key) ?? [0, 0];
      if (v === '1') c[0]++;
      c[1]++;
      counts.set(key, c);
    }
  }
  for (const a of uniqueAnchors(input.anchors)) {
    if (a.chrom !== input.chrom) continue;
    for (const s of rules.states) {
      if (!s.enabled) continue;
      for (const ds of datasets) {
        const [k, n] = counts.get(`${a.id}\u0001${s.id}\u0001${ds}`) ?? [0, 0];
        const ci = n ? wilsonInterval(k, n) : null;
        out.push({ anchor: a.id, state: s.id, dataset: ds, k, n, share: n ? k / n : null, lo: ci ? ci.low : null, hi: ci ? ci.high : null });
      }
    }
  }
  return out;
}

export interface JointRow { key: string; a: string; b: string; perDataset: Record<string, number>; total: number }

/**
 * Joint states of reads evaluated at two anchors: each read's state string at A (rule order, one character per
 * enabled state) and at B; one row per pair of strings, counted per dataset, most reads first.
 */
export function jointStates(rows: StateRow[], anchorA: string, anchorB: string, input: StateInput, rules: StateRuleSet): JointRow[] {
  const ids = rules.states.filter(s => s.enabled).map(s => s.id);
  const code = (r: StateRow) => ids.map(id => (own(r.states, id) ? r.states[id] : '.')).join('');
  // Joined by molecule (rowKey), never by a read name two molecules share.
  const atA = new Map<string, string>();
  for (const r of rows) if (r.anchor === anchorA) atA.set(rowKey(r), code(r));
  const map = new Map<string, JointRow>();
  for (const r of rows) {
    if (r.anchor !== anchorB) continue;
    const a = atA.get(rowKey(r));
    if (a === undefined) continue;
    const b = code(r);
    const key = `${a}|${b}`;
    const row = map.get(key) ?? { key, a, b, perDataset: Object.fromEntries(datasetOrder(input).map(d => [d, 0])), total: 0 };
    row.perDataset[r.dataset] = (own(row.perDataset, r.dataset) ? row.perDataset[r.dataset] : 0) + 1;
    row.total++;
    map.set(key, row);
  }
  return [...map.values()].sort((x, y) => y.total - x.total || (x.key < y.key ? -1 : x.key > y.key ? 1 : 0));
}

/** A state string as words: the states it is in ('1'), or "none"; '.' states are marked "?". */
export function jointLabel(code: string, rules: StateRuleSet): string {
  const states = rules.states.filter(s => s.enabled);
  const on = states.filter((s, i) => code[i] === '1').map(s => s.label);
  const unknown = states.some((_s, i) => code[i] === '.');
  return (on.length ? on.join(' + ') : 'none') + (unknown ? ' (?)' : '');
}

const fmt = (x: number | null) => (x === null ? '' : round6(x).toFixed(6));
const cell = (v: string) => v.replace(/[\t\r\n]+/g, ' ');

/** The table as TSV (the Python twin writes the same bytes). */
export function statesTsv(table: StateTableRow[], input: StateInput, rules: StateRuleSet): string {
  const anchors = new Map(uniqueAnchors(input.anchors).map(a => [a.id, a]));
  const labels = new Map(rules.states.map(s => [s.id, s.label]));
  const head = ['anchor', 'anchor_kind', 'anchor_label', 'chrom', 'pos', 'strand', 'state', 'state_label', 'dataset', 'reads_in_state', 'reads_evaluable', 'share', 'wilson_low', 'wilson_high'];
  const lines = [head.join('\t')];
  for (const r of table) {
    const a = anchors.get(r.anchor)!;
    lines.push([r.anchor, a.kind, a.label, a.chrom, String(a.pos), a.strand, r.state, labels.get(r.state) ?? r.state, r.dataset,
      String(r.k), String(r.n), fmt(r.share), fmt(r.lo), fmt(r.hi)].map(cell).join('\t'));
  }
  return lines.join('\n') + '\n';
}

/** The state's layer name when the states are put on the reads (and as a precomputed BAM declares it). */
export const stateLayerName = (stateId: string) => `st_${stateId}`;

/**
 * Rules that read precomputed state layers (services/state_rules_runtime.py precomputed_rules): each state holds when
 * its layer has a call in the windows the state reads, the read covering them as the state asks; no relabelling.
 */
/** States whose layer cannot carry them faithfully, read from the rules even when the BAM carries the other states:
 *  an absence leaves no calls; a dependency miss of '.' is not a call; and (audit 63 C-7) a state needing more than
 *  one call or a density test, whose layer (every anchor's supporting calls, merged) would let one anchor's calls
 *  satisfy another's count, or leave a zero-call density state with no call at all. */
export const layerlessState = (s: StateRule): boolean => s.negate || (s.dependsOn !== null && s.dependencyMiss === '.')
  || s.minCalls > 1 || s.density != null;

export function precomputedRules(rules: StateRuleSet, layers: Record<string, string>): StateRuleSet {
  return {
    ...rules,
    states: rules.states.filter(s => s.enabled).map(s => layerlessState(s) ? s : ({
      // Own keys only: a state id such as "constructor" is not an Object.prototype member (audit 63).
      ...s, targetLayers: [Object.prototype.hasOwnProperty.call(layers, s.id) ? layers[s.id] : stateLayerName(s.id)], sizeMin: 0, sizeMax: null, window: neededWindow(s), test: s.test === 'centre' || s.test === 'none' ? 'centre' as const : 'overlap' as const,
      // The dependency stays (audit 63): the layer merges every anchor's calls, so at this anchor the state holds only
      // where its prerequisite does here.
      minCalls: 1, negate: false, density: null, requireSpan: s.requireSpan, dependsOn: s.dependsOn,
    })),
  };
}

/**
 * What a run evaluates: with every dataset's BAM carrying the states (``precomputed``: {dataset: {state: layer}}), the
 * precomputed rules over the input; otherwise the rules as written. Each dataset names its layers itself (``st_<id>``
 * or ``<id>``), so every read's state layer is copied under ``st_<id>`` with its own dataset's mapping first
 * (services/state_rules_runtime.py precomputed_evaluation).
 */
export function precomputedEvaluation<T extends StateInput & { precomputed?: Record<string, Record<string, string>> }>(input: T, rules: StateRuleSet):
  { precomputed: boolean; input: T; rules: StateRuleSet } {
  const pre = input.precomputed ?? {};
  const datasets = input.datasets ?? [];
  const precomputed = datasets.length > 0 && datasets.every(d => own(pre, d) && !!pre[d]);
  if (!precomputed) return { precomputed, input, rules };
  const reads = input.reads.map(r => {
    const mapping = own(pre, r.dataset) ? pre[r.dataset] : undefined;
    if (!mapping) return r;
    let calls = r.calls;
    for (const [sid, name] of Object.entries(mapping)) {
      const canon = stateLayerName(sid);
      if (name === canon || !own(r.calls, name) || !r.calls[name]) continue;
      if (calls === r.calls) calls = { ...r.calls };
      calls[canon] = [...(Object.prototype.hasOwnProperty.call(calls, canon) ? calls[canon] : []), ...r.calls[name]];
      // Moved, not copied: under its own name a state layer would count as a footprint layer for recomputed states.
      delete calls[name];
    }
    return calls === r.calls ? r : { ...r, calls };
  });
  return { precomputed, input: { ...input, reads }, rules: precomputedRules(rules, {}) };
}
