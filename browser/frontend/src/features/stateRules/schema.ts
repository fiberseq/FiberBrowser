/**
 * State rules (Find › State rules, HUB_32 P5b): the rule-set file format, its defaults and its normaliser.
 *
 * A rule set is a JSON file (`*.staterules.json`, schema `fiberbrowser.state_rules.v1`) the user owns. Each state is a
 * condition on a read's calls relative to an anchor (a TSS, a TES or a site), strand-aware:
 * - which calls: `targetLayers` (empty = any footprint layer), `sizeMin` / `sizeMax` — the same per-call fields as a
 *   Labeling colour rule (ColorRule), matched by the same function (utils/ruleMatching.ts footprintMatchesRule);
 * - where: `window` [from, to) in bp relative to the anchor (negative = upstream on the anchor's strand);
 * - how: `test` overlap | span (one call covers the whole window) | centre (call centre in the window) | none,
 *   at least `minCalls` calls, or fewer with `negate`;
 * - optional `density`: matching calls per kb (by centre) in its own window, between `minPerKb` and `maxPerKb`;
 * - optional `requireSpan`: the read must cover this window too (otherwise the state is not evaluable, '.');
 * - optional `dependsOn`: another state (listed above this one) must be '1' (or '0'); when it isn't, this state is
 *   `dependencyMiss` ('0' by default, or '.' to leave the read out).
 * - `coverage`: 'window' (default: the read covers every window the state reads) or 'overlap' (it touches them).
 *
 * The normaliser is mirrored line for line by browser/services/state_rules.py (normalize_rule_set); the golden
 * (tests/fixtures/state_rules/golden.json) pins both.
 */

export const STATE_RULES_SCHEMA = 'fiberbrowser.state_rules.v1';
export const MAX_STATES = 32;
export const MAX_LAYERS = 8;
/** Colours given to states without one (distinct on light and dark read tracks). */
export const STATE_PALETTE = ['#0d9488', '#d97706', '#7c3aed', '#dc2626', '#2563eb', '#65a30d', '#db2777', '#475569'];

export type StateTest = 'overlap' | 'span' | 'centre' | 'none';
export interface RelWindow { from: number; to: number }
export interface StateDensity extends RelWindow { minPerKb: number; maxPerKb: number | null }
export interface StateDependency { state: string; value: '1' | '0' }

export interface StateRule {
  id: string;
  label: string;
  colour: string;
  targetLayers: string[];
  sizeMin: number;
  sizeMax: number | null;
  window: RelWindow;
  test: StateTest;
  minCalls: number;
  negate: boolean;
  density: StateDensity | null;
  requireSpan: RelWindow | null;
  dependsOn: StateDependency | null;
  dependencyMiss: '0' | '.';
  coverage: 'window' | 'overlap';
  enabled: boolean;
}

export interface StateRuleSet { schema: typeof STATE_RULES_SCHEMA; name: string; states: StateRule[] }

export const DEFAULT_STATE: Omit<StateRule, 'id' | 'label' | 'colour'> = {
  targetLayers: ['tf'], sizeMin: 0, sizeMax: null, window: { from: -50, to: 50 }, test: 'overlap', minCalls: 1,
  negate: false, density: null, requireSpan: null, dependsOn: null, dependencyMiss: '0', coverage: 'window', enabled: true,
};

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);
const num = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
/** Math.round(clamp(v)) with halves up (the Python side uses floor(v + 0.5)). */
const int = (v: unknown, lo: number, hi: number, d: number): number => (num(v) ? Math.floor(Math.min(hi, Math.max(lo, v)) + 0.5) : d);
const text = (v: unknown, max: number, d: string): string => {
  const t = typeof v === 'string' ? v.trim().replace(/\s+/g, ' ') : '';
  return t ? t.slice(0, max) : d;
};

/** A state id: lower-case letters, digits and underscores, starting with a letter, at most 32 characters. */
export function stateSlug(v: unknown, d: string): string {
  let s = (typeof v === 'string' ? v : '').toLowerCase().replace(/[^a-z0-9_]+/g, '_').replace(/_+/g, '_').replace(/^_+|_+$/g, '');
  if (!s) s = d;
  if (!/^[a-z]/.test(s)) s = `s_${s}`;
  return s.slice(0, 32).replace(/_+$/g, '');
}

const LAYER_RE = /^[A-Za-z][A-Za-z0-9_.-]{0,31}$/;
const RANGE = 1_000_000;

function relWindow(v: unknown, d: RelWindow): RelWindow {
  if (!isObj(v)) return { ...d };
  const from = int(v.from, -RANGE, RANGE, d.from);
  let to = int(v.to, -RANGE, RANGE, d.to);
  if (to <= from) to = from + 1;
  return { from, to };
}

function layers(raw: Record<string, unknown>): string[] {
  let list: unknown = raw.targetLayers;
  if (!Array.isArray(list)) {
    if (typeof raw.source === 'string') list = raw.source.trim() === 'any' ? [] : [raw.source.trim()];
    else return [...DEFAULT_STATE.targetLayers];
  }
  const out: string[] = [];
  for (const l of list as unknown[]) {
    if (typeof l === 'string' && LAYER_RE.test(l) && !out.includes(l) && out.length < MAX_LAYERS) out.push(l);
  }
  return out;
}

export function normalizeState(raw: unknown, index: number): StateRule {
  const r = isObj(raw) ? raw : {};
  const id = stateSlug(r.id ?? r.label, `state_${index + 1}`);
  const sizeMin = int(r.sizeMin, 0, 100_000, DEFAULT_STATE.sizeMin);
  let sizeMax: number | null = num(r.sizeMax) ? int(r.sizeMax, 0, 100_000, 0) : null;
  if (sizeMax !== null && sizeMax < sizeMin) sizeMax = sizeMin;
  const window = relWindow(r.window, DEFAULT_STATE.window);
  const t = r.test === 'center' ? 'centre' : r.test;
  let density: StateDensity | null = null;
  if (isObj(r.density)) {
    const w = relWindow(r.density, window);
    const minPerKb = num(r.density.minPerKb) && r.density.minPerKb > 0 ? r.density.minPerKb : 0;
    let maxPerKb = num(r.density.maxPerKb) && r.density.maxPerKb >= 0 ? r.density.maxPerKb : null;
    if (maxPerKb !== null && maxPerKb < minPerKb) maxPerKb = minPerKb;
    density = { ...w, minPerKb, maxPerKb };
  }
  const dep = isObj(r.dependsOn) && typeof r.dependsOn.state === 'string' && r.dependsOn.state.trim()
    ? { state: stateSlug(r.dependsOn.state, 'state'), value: r.dependsOn.value === '0' ? '0' as const : '1' as const } : null;
  return {
    id,
    label: text(r.label, 60, id),
    colour: typeof r.colour === 'string' && /^#[0-9a-fA-F]{6}$/.test(r.colour) ? r.colour.toLowerCase() : STATE_PALETTE[index % STATE_PALETTE.length],
    targetLayers: layers(r),
    sizeMin,
    sizeMax,
    window,
    test: t === 'overlap' || t === 'span' || t === 'centre' || t === 'none' ? t : DEFAULT_STATE.test,
    minCalls: int(r.minCalls, 1, 1000, DEFAULT_STATE.minCalls),
    negate: r.negate === true,
    density,
    requireSpan: isObj(r.requireSpan) ? relWindow(r.requireSpan, window) : null,
    dependsOn: dep,
    dependencyMiss: r.dependencyMiss === '.' ? '.' : '0',
    coverage: r.coverage === 'overlap' ? 'overlap' : 'window',
    enabled: r.enabled !== false,
  };
}

/** A rule set from any JSON: every field defaulted, ids unique, dependencies only on states listed above (no cycles). */
export function normalizeRuleSet(raw: unknown): StateRuleSet {
  const r = isObj(raw) ? raw : {};
  const list = Array.isArray(r.states) ? r.states.filter(isObj).slice(0, MAX_STATES) : [];
  const states: StateRule[] = [];
  const seen = new Set<string>();
  list.forEach((item, i) => {
    const s = normalizeState(item, i);
    let id = s.id;
    for (let n = 2; seen.has(id); n++) id = `${s.id.slice(0, 28)}_${n}`;
    seen.add(id);
    if (s.dependsOn && !states.some(p => p.id === s.dependsOn!.state)) s.dependsOn = null;
    states.push({ ...s, id });
  });
  return { schema: STATE_RULES_SCHEMA, name: text(r.name, 80, 'Untitled rules'), states };
}

/**
 * The built-in example: illustrative only (round windows chosen to show each kind of test on any data; not tuned to
 * any organism or assay). Real rule sets are the user's own files.
 */
export const ILLUSTRATIVE_RULES: StateRuleSet = normalizeRuleSet({
  name: 'Illustrative example (not tuned)',
  states: [
    { id: 'promoter_bound', label: 'Promoter-bound', colour: '#0d9488', targetLayers: ['tf'], sizeMin: 10, sizeMax: 60,
      window: { from: -120, to: 120 }, test: 'overlap' },
    { id: 'nf_promoter', label: 'Nucleosome-free promoter', colour: '#d97706', targetLayers: ['nuc'], sizeMin: 110,
      window: { from: -150, to: 50 }, test: 'overlap', negate: true },
    { id: 'body_footprint', label: 'Body footprint', colour: '#7c3aed', targetLayers: ['tf'], sizeMin: 10, sizeMax: 60,
      window: { from: 250, to: 1250 }, test: 'none', density: { from: 250, to: 1250, minPerKb: 4 } },
  ],
});

/** A new state for the editor (a unique id, the next palette colour). */
export function newState(set: StateRuleSet): StateRule {
  const n = set.states.length;
  let i = n + 1;
  while (set.states.some(s => s.id === `state_${i}`)) i++;
  return normalizeState({ id: `state_${i}`, label: `State ${i}` }, n);
}
