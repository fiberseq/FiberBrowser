/**
 * Find › State rules (HUB_32 P5b): anchored, rules-based read states (the Transcription panel's replacement).
 *
 * - Anchors in view: TSS and/or TES of the genes in view (the loaded annotation), picked genes, a BED file of sites or
 *   a TSS/TES table (typed paths; never a native dialog).
 * - The rule set: a list of states, each edited in place (source layers, size range, window, test, density, required
 *   span, dependency); add, duplicate, delete; load and save a JSON file by path. The built-in example is illustrative.
 * - Run: the server's working set over the anchors' windows (/api/state_rules/input), labelled here with the
 *   TypeScript engine; the server labels the same input with its Python twin, puts the states on the reads as layers
 *   st_<id> and says whether the two tables are equal. A BAM that already carries the states is read directly
 *   ("precomputed").
 * - Results: anchor × state, the share of evaluable reads per dataset with Wilson 95% intervals; joint states for two
 *   anchors; Select adds a state at an anchor to the one selection (Combinations, Associate, Differential use it).
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { AnalysisButton } from '../../components/controls/shared/AnalysisControls';
import { downloadTextFile } from '../../utils/analysisExport';
import { sameChrom } from '../../utils/chromAliases';
import { hitSelectionEntry } from '../hub/hubState';
import { hubSelection, setHubSelection } from '../hub/hubSelectionStore';
import { hiddenReadsByDataset, restrictedReadsByDataset } from '../hub/selectionParity';
import { scopeDigestOf } from '../../utils/panelDisplayScope';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { explicitReadFilterQuery } from '../../utils/signalFilters';
import type { HubTabProps } from '../hub/tabRegistry';
import { anchorsFromGenes, type GeneLike } from './anchors';
import { anchorsFromFile, fetchStateInput, labelStates, loadRuleFile, saveRuleFile } from './api';
import { beginStateRun, onStateRulesRun, outcomePatch, stateRunReadFilters, takeStateRulesRunRequest, type AnchorMode, type StateRun, type StateRulesConfig } from './config';
import { jointLabel, jointStates, labelReads, neededWindow, precomputedEvaluation, toRef, stateTable, statesTsv, uniqueAnchors, type StateAnchor, type StateTableRow } from './engine';
import { STATE_RULES_COLOUR, StateRulesIcon } from './icon';
import { reconcileStateSelection, stateHit, stateRuleSets, STATE_TYPE } from './provider';
import { newState, normalizeRuleSet, type StateRule, type StateRuleSet } from './schema';

/** The input and rules a run labelled, for the joint card's recounts: kept per run (``at``), never across runs or a
 *  replaced session (audit 63 C-19). */
let lastRunInput: { at: number; input: never; rules: StateRuleSet } | null = null;
export const stateRunInputFor = (at: number) => (lastRunInput && lastRunInput.at === at ? lastRunInput : null);
export function clearStateRunInputForTests(): void { lastRunInput = null; }

/** A run's read basis: its read filters and the reads hidden with Hide read (a change of either: "Run again"). */
function readBasisNow(datasetIds?: string[]): string {
  const hidden = hiddenReadsByDataset(useBrowserStore.getState());
  const keep = datasetIds ? Object.fromEntries(Object.entries(hidden).filter(([d]) => datasetIds.includes(d))) : hidden;
  const shown = restrictedReadsByDataset(useBrowserStore.getState(), datasetIds);
  return `${stateRunReadFilters()}${Object.keys(keep).length ? `#hidden=${JSON.stringify(keep)}` : ''}`
    // (a digest per dataset: a focused cluster's reads can be thousands of ids)
    + `${Object.keys(shown).length ? `#shown=${Object.entries(shown).sort(([a], [b]) => a.localeCompare(b))
      .map(([d, ids]) => `${d}:${scopeDigestOf({ read_ids: ids })}`).join(',')}` : ''}`;
}

const pct = (v: number | null | undefined, d = 0) => (v == null || !Number.isFinite(v) ? '—' : `${(100 * v).toFixed(d)}%`);
const MODE_LABEL: Record<AnchorMode, string> = { genes: 'Genes in view', picked: 'Picked genes', bed: 'BED sites', table: 'TSS/TES table' };

/** One line for a state: source, size, window, test (and density, span, dependency). */
export function describeState(s: StateRule, rules: StateRuleSet): string {
  const src = s.targetLayers.length ? s.targetLayers.join('/') : 'any footprint layer';
  const size = s.sizeMax === null ? (s.sizeMin ? `≥ ${s.sizeMin} bp` : 'any size') : `${s.sizeMin}–${s.sizeMax} bp`;
  const parts = [`${src} · ${size}`];
  if (s.test !== 'none') parts.push(`${s.negate ? `< ${s.minCalls}` : `≥ ${s.minCalls}`} ${s.test === 'centre' ? 'centred in' : s.test === 'span' ? 'spanning' : 'overlapping'} ${s.window.from}..${s.window.to}`);
  if (s.density) parts.push(`${s.density.minPerKb}${s.density.maxPerKb !== null ? `–${s.density.maxPerKb}` : '+'} per kb in ${s.density.from}..${s.density.to}`);
  if (s.requireSpan) parts.push(`read spans ${s.requireSpan.from}..${s.requireSpan.to}`);
  if (s.dependsOn) parts.push(`if ${rules.states.find(x => x.id === s.dependsOn!.state)?.label ?? s.dependsOn.state} = ${s.dependsOn.value}`);
  return parts.join(' · ');
}

function NumberBox({ value, onChange, label, testId, allowNull, step }: { value: number | null; onChange: (v: number | null) => void; label: string; testId: string; allowNull?: boolean; step?: number }) {
  return (
    <label className="flex flex-col gap-0.5 text-[11px] text-gray-500 dark:text-gray-400">
      {label}
      <input type="number" data-testid={testId} step={step ?? 1} value={value ?? ''} placeholder={allowNull ? 'none' : undefined}
        onChange={e => { const t = e.target.value; if (t === '' && allowNull) onChange(null); else if (Number.isFinite(Number(t)) && t !== '') onChange(Number(t)); }}
        className="input-tool text-xs w-20 tabular-nums" />
    </label>
  );
}

function StateEditor({ state, rules, onChange }: { state: StateRule; rules: StateRuleSet; onChange: (s: StateRule) => void }) {
  const set = (patch: Partial<StateRule>) => onChange({ ...state, ...patch });
  const earlier = rules.states.slice(0, rules.states.findIndex(s => s.id === state.id));
  return (
    <div data-testid="sr-editor" className="mt-2 rounded-fb border border-gray-200 dark:border-white/10 bg-gray-50/60 dark:bg-white/5 p-2 space-y-2">
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-0.5 text-[11px] text-gray-500">Name
          <input data-testid="sr-edit-label" value={state.label} onChange={e => set({ label: e.target.value })} className="input-tool text-xs w-44" /></label>
        <label className="flex flex-col gap-0.5 text-[11px] text-gray-500">Colour
          <input type="color" data-testid="sr-edit-colour" value={state.colour} onChange={e => set({ colour: e.target.value })} className="h-6 w-10" /></label>
        <label className="flex flex-col gap-0.5 text-[11px] text-gray-500">Source layers
          <input data-testid="sr-edit-layers" value={state.targetLayers.join(',')} placeholder="any footprint layer"
            title="Comma-separated layer names (tf, nuc, msp/fire, footprint, or any layer the dataset has); empty = any footprint layer"
            onChange={e => set({ targetLayers: e.target.value.split(',').map(x => x.trim()).filter(Boolean) })} className="input-tool text-xs w-32" /></label>
        <NumberBox label="Size min (bp)" testId="sr-edit-size-min" value={state.sizeMin} onChange={v => set({ sizeMin: v ?? 0 })} />
        <NumberBox label="Size max (bp)" testId="sr-edit-size-max" value={state.sizeMax} allowNull onChange={v => set({ sizeMax: v })} />
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <NumberBox label="Window from" testId="sr-edit-from" value={state.window.from} onChange={v => set({ window: { ...state.window, from: v ?? 0 } })} />
        <NumberBox label="Window to" testId="sr-edit-to" value={state.window.to} onChange={v => set({ window: { ...state.window, to: v ?? 0 } })} />
        <label className="flex flex-col gap-0.5 text-[11px] text-gray-500">Test
          <select data-testid="sr-edit-test" value={state.test} onChange={e => set({ test: e.target.value as StateRule['test'] })} className="input-tool text-xs">
            <option value="overlap">overlaps the window</option><option value="span">spans the window</option>
            <option value="centre">centre in the window</option><option value="none">none (density only)</option>
          </select></label>
        <NumberBox label="Minimum calls" testId="sr-edit-min-calls" value={state.minCalls} onChange={v => set({ minCalls: v ?? 1 })} />
        <label className="flex items-center gap-1 text-[11px] text-gray-600 dark:text-gray-300 pb-1">
          <input type="checkbox" data-testid="sr-edit-negate" checked={state.negate} onChange={e => set({ negate: e.target.checked })} /> Invert: fewer than this</label>
        <label className="flex flex-col gap-0.5 text-[11px] text-gray-500">Read must cover
          <select data-testid="sr-edit-coverage" value={state.coverage} onChange={e => set({ coverage: e.target.value as StateRule['coverage'] })} className="input-tool text-xs">
            <option value="window">the windows</option><option value="overlap">part of them</option></select></label>
      </div>
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex items-center gap-1 text-[11px] text-gray-600 dark:text-gray-300 pb-1">
          <input type="checkbox" data-testid="sr-edit-density" checked={!!state.density}
            onChange={e => set({ density: e.target.checked ? { from: state.window.from, to: state.window.to, minPerKb: 1, maxPerKb: null } : null })} /> Density</label>
        {state.density && <>
          <NumberBox label="from" testId="sr-edit-density-from" value={state.density.from} onChange={v => set({ density: { ...state.density!, from: v ?? 0 } })} />
          <NumberBox label="to" testId="sr-edit-density-to" value={state.density.to} onChange={v => set({ density: { ...state.density!, to: v ?? 0 } })} />
          <NumberBox label="min per kb" step={0.5} testId="sr-edit-density-min" value={state.density.minPerKb} onChange={v => set({ density: { ...state.density!, minPerKb: v ?? 0 } })} />
          <NumberBox label="max per kb" step={0.5} allowNull testId="sr-edit-density-max" value={state.density.maxPerKb} onChange={v => set({ density: { ...state.density!, maxPerKb: v } })} />
        </>}
        <label className="flex items-center gap-1 text-[11px] text-gray-600 dark:text-gray-300 pb-1 ml-2">
          <input type="checkbox" data-testid="sr-edit-span" checked={!!state.requireSpan}
            onChange={e => set({ requireSpan: e.target.checked ? { ...state.window } : null })} /> Read spans</label>
        {state.requireSpan && <>
          <NumberBox label="from" testId="sr-edit-span-from" value={state.requireSpan.from} onChange={v => set({ requireSpan: { ...state.requireSpan!, from: v ?? 0 } })} />
          <NumberBox label="to" testId="sr-edit-span-to" value={state.requireSpan.to} onChange={v => set({ requireSpan: { ...state.requireSpan!, to: v ?? 0 } })} />
        </>}
        <label className="flex flex-col gap-0.5 text-[11px] text-gray-500 ml-2">Only if
          <select data-testid="sr-edit-depends" value={state.dependsOn ? `${state.dependsOn.state}|${state.dependsOn.value}` : ''}
            onChange={e => { const [st, v] = e.target.value.split('|'); set({ dependsOn: st ? { state: st, value: v === '0' ? '0' : '1' } : null }); }} className="input-tool text-xs">
            <option value="">(no dependency)</option>
            {earlier.flatMap(p => [<option key={`${p.id}1`} value={`${p.id}|1`}>{p.label} = in state</option>, <option key={`${p.id}0`} value={`${p.id}|0`}>{p.label} = not in state</option>])}
          </select></label>
      </div>
      <div className="text-[10.5px] text-gray-500">Windows are bp relative to the anchor on its strand (negative = upstream). A read that does not cover what a state reads is not counted for it.</div>
    </div>
  );
}

export function StateRulesTab(_props: HubTabProps) {
  const { cfg, setCfg, chrom, start, end, genes, datasets, setDatasets } = useBrowserStore(useShallow(s => ({
    cfg: s.stateRules, setCfg: s.setStateRules, chrom: s.chrom, start: s.start, end: s.end, genes: s.genes as GeneLike[],
    datasets: s.datasets, setDatasets: s.setDatasets })));
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ tone: 'info' | 'error'; text: string } | null>(null);
  const [geneFilter, setGeneFilter] = useState('');
  const rules = cfg.rules;
  const run = cfg.lastRun;
  // The view's read filters now (a change after a run: the table describes the reads it read then).
  useReadActionsStore(st => st.excludedReadIds);   // Hide read changes the read basis too
  const filtersNow = useBrowserStore(() => readBasisNow(run?.datasets));
  const otherFilters = Boolean(run?.readFilters) && run!.readFilters !== filtersNow;

  const viewGenes = useMemo(() => genes.filter(g => sameChrom(g.chrom, chrom) && g.end > start && g.start < end), [genes, chrom, start, end]);
  const geneNames = useMemo(() => [...new Set(viewGenes.map(g => (g.name || g.id || '').trim()).filter(Boolean))].sort(), [viewGenes]);

  // A notebook's set_state_rules(run=True): run when shown.
  const runRef = useRef<() => void>(() => {});
  runRef.current = () => { const req = takeStateRulesRunRequest(); if (req !== null) void doRun(req); };
  useEffect(() => { runRef.current(); return onStateRulesRun(() => runRef.current()); }, []);

  const setRules = (next: StateRuleSet) => setCfg({ rules: normalizeRuleSet(next) });
  const updateState = (s: StateRule) => setRules({ ...rules, states: rules.states.map(x => (x.id === s.id ? s : x)) });

  async function anchorsNow(cfg: StateRulesConfig, genes: GeneLike[], viewGenes: GeneLike[]): Promise<StateAnchor[]> {
    if (cfg.anchorMode === 'genes') return anchorsFromGenes(viewGenes, cfg.kinds);
    if (cfg.anchorMode === 'picked') {
      const want = new Set(cfg.pickedGenes);
      return anchorsFromGenes(genes.filter(g => want.has((g.name || g.id || '').trim())), cfg.kinds);
    }
    const path = cfg.anchorMode === 'bed' ? cfg.bedPath : cfg.tablePath;
    if (!path.trim()) throw new Error(cfg.anchorMode === 'bed' ? 'Type the path of a BED file of sites' : 'Type the path of a TSS/TES table');
    const got = (await anchorsFromFile(path.trim(), cfg.bedAnchor)).anchors;
    return cfg.anchorMode === 'table' ? got.filter(a => a.kind === 'site' || cfg.kinds.includes(a.kind as 'tss' | 'tes')) : got;
  }

  async function doRun(request?: string) {
    // The newest run wins: an older one answering late never writes its table, request status or message over it.
    const stale = beginStateRun();
    const REPLACED = 'Replaced by a newer State rules run';
    // Everything from the store now, never this render's values: a notebook's set_state_rules(rules, run=True)
    // reaches a mounted tab before React renders the new config (audit 63 C-21).
    const snap = useBrowserStore.getState();
    const cfg = snap.stateRules, rules = cfg.rules, chrom = snap.chrom, start = snap.start, end = snap.end;
    const genes = snap.genes as GeneLike[], datasets = snap.datasets;
    const viewGenes = genes.filter(g => sameChrom(g.chrom, chrom) && g.end > start && g.start < end);
    setBusy(true);
    setMessage(null);
    // A request's status is written only while it is still the current request (a newer one owns the slot).
    const ownsSlot = () => !!request && useBrowserStore.getState().stateRules.runRequest?.id === request;
    if (request && ownsSlot()) setCfg({ runRequest: { id: request, status: 'running', at: Date.now() } });
    try {
      const all = await anchorsNow(cfg, genes, viewGenes);
      // Anchors in view: those whose windows (any enabled state's) overlap the view.
      const inView = (a: StateAnchor) => sameChrom(a.chrom, chrom) && rules.states.filter(s => s.enabled).some(s => {
        const [x, y] = toRef(neededWindow(s), a);
        return x < end && y > start;
      });
      const anchors = uniqueAnchors(all.filter(inView));   // one anchor per id (audit 63 e4)
      if (!anchors.length) throw new Error(all.length ? `None of the ${all.length} anchors is in view: go to them (or zoom out).` : 'No anchors: pick genes in view, a TSS/TES table or a BED file of sites.');
      // view: Spanning reads only spans the view, as the read track's does (the server applies it when it is on).
      // One read basis for the whole run (audit 63 C-10): the read filters as the URL says them now, sent with both
      // requests, and the reads hidden with Hide read (the read track leaves them out, so the run does).
      const ids = datasets.map(d => d.id);
      // Every filter explicit, defaults included: fetchJson's signalFilterUrl adds only what a URL lacks, so a
      // filter changed while /input runs can't reach /label (one population per run).
      const query = explicitReadFilterQuery();
      const hidden = Object.fromEntries(Object.entries(hiddenReadsByDataset(useBrowserStore.getState())).filter(([d]) => ids.includes(d)));
      // The reads the panels show when they restrict them (Keep only, focus): before the cap, as Hide read (3.1.4
      // merge Codex #7).
      const shownIds = restrictedReadsByDataset(useBrowserStore.getState(), ids);
      const scope = { rules, anchors, dataset_ids: ids, chrom: anchors[0].chrom, view: [start, end] as [number, number],
        ...(Object.keys(hidden).length ? { hidden_reads: hidden } : {}),
        ...(Object.keys(shownIds).length ? { read_ids: shownIds } : {}) };
      const readFilters = readBasisNow(ids);
      const input = await fetchStateInput(scope, undefined, query);
      if (stale()) throw new Error(REPLACED);
      const { precomputed, input: evalInput, rules: evalRules } = precomputedEvaluation(input, rules);
      const rows = labelReads(evalInput, evalRules);
      const table = stateTable(rows, evalInput, evalRules);
      const ja = input.anchors[0]?.id, jb = input.anchors[1]?.id;
      const next: StateRun = {
        at: Date.now(), mode: precomputed ? 'precomputed' : 'rules', chrom: input.chrom, start: input.start, end: input.end,
        datasets: input.datasets, anchors: input.anchors, table, rules: evalRules, readCount: input.reads.length, truncated: input.truncated ?? {}, readFilters,
        ...(input.clipped && Object.keys(input.clipped).length ? { clipped: input.clipped } : {}),
        engineCheck: null, joint: ja && jb ? { a: ja, b: jb, rows: jointStates(rows, ja, jb, evalInput, evalRules) } : null,
        ...(request ? { request } : {}), sourceRules: rules, view: [start, end],
        ...(Object.keys(hidden).length ? { hiddenReads: hidden } : {}),
        ...(Object.keys(shownIds).length ? { shownReads: shownIds } : {}),
      };
      lastRunInput = { at: next.at, input: evalInput as never, rules: evalRules };
      setCfg({ lastRun: next });
      // A selected state hit this run labelled again takes its new definition (an edited rule; audit 63 C-9).
      setHubSelection(cur => reconcileStateSelection(cur, next, (anchor, st) => {
        const set = stateRuleSets(useBrowserStore.getState(), { chrom: anchor.chrom, start: 0, end: Number.MAX_SAFE_INTEGER }).find(x => x.setId.endsWith(anchor.id));
        const hit = stateHit(next, anchor, st);
        return hitSelectionEntry(set ?? { setId: hit.setId, typeId: 'state.rule', type: STATE_TYPE, datasets: next.datasets } as never, hit);
      }));
      setMessage({ tone: 'info', text: `${input.reads.length.toLocaleString()} reads at ${input.anchors.length} anchor${input.anchors.length === 1 ? '' : 's'}${precomputed ? ' · read from precomputed state layers' : ''}.` });
      // The server: the Python engine on the same input (a parity check) and the state layers on the reads.
      const server = await labelStates({ ...scope, layers: cfg.makeLayers && !precomputed }, undefined, query);
      if (stale()) throw new Error(REPLACED);
      const equal = JSON.stringify(server.table) === JSON.stringify(table);
      const list = (server as unknown as { dataset_list?: typeof datasets }).dataset_list;
      if (list?.length) setDatasets(list);
      setCfg(c => ({ lastRun: c.lastRun && c.lastRun.at === next.at ? { ...c.lastRun, engineCheck: equal ? 'equal' : 'differs', layers: server.layers } : c.lastRun }));
      // The request's own outcome, whoever owns the slot now (audit 63 e4).
      if (request) setCfg(c => ({ ...outcomePatch(c, { id: request, status: 'done' }),
        ...(ownsSlot() ? { runRequest: { id: request, status: 'done' as const, at: Date.now() } } : {}) }));
    } catch (e) {
      const text = e instanceof Error ? e.message : String(e);
      if (!stale()) setMessage({ tone: 'error', text });
      // A replaced run's own notebook request says so (the newer run reports its own); never another request's status.
      if (ownsSlot()) {
        setCfg({ runRequest: { id: request!, status: 'error', message: stale() ? REPLACED : text, at: Date.now() } });
      }
      // Its outcome whoever owns the slot: a failed run that lost the slot to a newer request still reads back as
      // failed, never as done (audit 63 e4). A replacement already recorded is kept.
      if (request) setCfg(c => (c.requestOutcomes ?? []).some(o => o.id === request && o.status === 'replaced') ? {}
        : outcomePatch(c, stale() ? { id: request, status: 'replaced', message: REPLACED } : { id: request, status: 'error', message: text }));
    } finally {
      if (!stale.superseded()) setBusy(false);
    }
  }

  async function doLoad() {
    try { const r = await loadRuleFile(cfg.path); setCfg({ rules: r.rules, path: r.path, editing: null }); setMessage({ tone: 'info', text: `Loaded ${r.rules.states.length} states from ${r.path.split(/[\\/]/).pop()}.` }); }
    catch (e) { setMessage({ tone: 'error', text: e instanceof Error ? e.message : String(e) }); }
  }
  async function doSave() {
    try { const r = await saveRuleFile(cfg.path, rules); setCfg({ path: r.path }); setMessage({ tone: 'info', text: `Saved ${r.path.split(/[\\/]/).pop()}.` }); }
    catch (e) { setMessage({ tone: 'error', text: e instanceof Error ? e.message : String(e) }); }
  }

  function selectState(anchor: StateAnchor, stateId: string) {
    if (!run) return;
    const st = run.rules.states.find(s => s.id === stateId);
    if (!st) return;
    const s = useBrowserStore.getState();
    const set = stateRuleSets(s, { chrom: anchor.chrom, start: 0, end: Number.MAX_SAFE_INTEGER }).find(x => x.setId.endsWith(anchor.id));
    const hit = stateHit(run, anchor, st);
    const entry = hitSelectionEntry(set ?? { setId: hit.setId, typeId: 'state.rule', type: STATE_TYPE, datasets: run.datasets } as never, hit);
    setHubSelection(cur => (cur.some(h => h.setId === entry.setId && h.hitId === entry.hitId) ? cur : [...cur, entry]));
  }
  const selected = useBrowserStore(s => hubSelection(s));
  const isSelected = (anchorId: string, stateId: string) => selected.some(h => h.hitId === `state:${anchorId}:${stateId}`);

  const tableByRow = useMemo(() => {
    const m = new Map<string, Map<string, StateTableRow>>();
    for (const r of run?.table ?? []) {
      const key = `${r.anchor}\u0001${r.state}`;
      if (!m.has(key)) m.set(key, new Map());
      m.get(key)!.set(r.dataset, r);
    }
    return m;
  }, [run]);
  const dsLabel = (id: string) => datasets.find(d => d.id === id)?.label ?? id;
  const editing = rules.states.find(s => s.id === cfg.editing) ?? null;

  return (
    <div data-testid="hub-state-rules" className="flex flex-col gap-3 p-3 text-xs text-gray-700 dark:text-gray-200">
      <div className="flex items-center gap-2">
        <span className="inline-flex h-7 w-7 items-center justify-center rounded-fb text-white" style={{ background: STATE_RULES_COLOUR }}><StateRulesIcon size={16} /></span>
        <span className="text-sm font-medium text-gray-600 dark:text-gray-300">Anchored read states</span>
        <span className="rounded px-1.5 py-0.5 text-[10px] font-semibold tracking-wide text-amber-800 bg-amber-100 dark:bg-amber-900/40 dark:text-amber-200">PREVIEW</span>
        {run?.mode === 'precomputed' && <span data-testid="sr-precomputed" className="rounded px-1.5 py-0.5 text-[10px] font-semibold text-white" style={{ background: STATE_RULES_COLOUR }}
          title="These BAMs already carry the state layers (@CO MA-TYPES): the states are read from them, with no relabelling">precomputed</span>}
        <div className="ml-auto flex items-center gap-2">
          <label className="flex items-center gap-1 text-[11px] text-gray-600 dark:text-gray-300" title="Put the states on the reads as layers st_<id> (colours, metaprofiles, filters, Plots, Quantify)">
            <input type="checkbox" data-testid="sr-make-layers" checked={cfg.makeLayers} onChange={e => setCfg({ makeLayers: e.target.checked })} /> State layers on the reads</label>
          <AnalysisButton variant="primary" theme="indigo" size="sm" data-testid="sr-run" disabled={busy || !rules.states.some(s => s.enabled)} onClick={() => void doRun()}>
            {busy ? 'Labelling…' : run ? 'Run again' : 'Run'}</AnalysisButton>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2" data-testid="sr-anchors">
        <span className="text-gray-500">Anchors</span>
        <div className="inline-flex rounded-fb border border-gray-200 dark:border-white/10 overflow-hidden">
          {(Object.keys(MODE_LABEL) as AnchorMode[]).map(m => (
            <button key={m} type="button" data-testid={`sr-anchor-mode-${m}`} aria-pressed={cfg.anchorMode === m} onClick={() => setCfg({ anchorMode: m })}
              className={`px-2 py-1 text-xs ${cfg.anchorMode === m ? 'bg-gray-900 text-white dark:bg-white dark:text-gray-900' : 'hover:bg-gray-50 dark:hover:bg-white/5'}`}>{MODE_LABEL[m]}</button>))}
        </div>
        {cfg.anchorMode !== 'bed' && (['tss', 'tes'] as const).map(k => (
          <label key={k} className="flex items-center gap-1"><input type="checkbox" data-testid={`sr-kind-${k}`} checked={cfg.kinds.includes(k)}
            onChange={e => setCfg({ kinds: e.target.checked ? [...cfg.kinds, k] : cfg.kinds.filter(x => x !== k) })} />{k.toUpperCase()}</label>))}
        {cfg.anchorMode === 'genes' && <span className="text-gray-500">{geneNames.length} gene{geneNames.length === 1 ? '' : 's'} in view</span>}
        {cfg.anchorMode === 'bed' && <>
          <input data-testid="sr-bed-path" value={cfg.bedPath} onChange={e => setCfg({ bedPath: e.target.value })} placeholder="path/to/sites.bed" className="input-tool text-xs w-72" />
          <select data-testid="sr-bed-anchor" value={cfg.bedAnchor} onChange={e => setCfg({ bedAnchor: e.target.value as 'centre' | 'start' })} className="input-tool text-xs">
            <option value="centre">site centre</option><option value="start">site start (strand-aware)</option></select></>}
        {cfg.anchorMode === 'table' && <input data-testid="sr-table-path" value={cfg.tablePath} onChange={e => setCfg({ tablePath: e.target.value })}
          placeholder="path/to/genes.tsv (chrom, tss, strand, name, tes)" className="input-tool text-xs w-80" />}
        <span className="text-[10.5px] text-gray-500">TSS = first base of the gene on its strand; TES = its last base (the annotated gene end).</span>
      </div>
      {cfg.anchorMode === 'picked' && (
        <div className="rounded-fb border border-gray-200 dark:border-white/10 p-2" data-testid="sr-picked-genes">
          <div className="flex items-center gap-2 mb-1">
            <input value={geneFilter} onChange={e => setGeneFilter(e.target.value)} placeholder="Filter genes in view" className="input-tool text-xs w-48" />
            <span className="text-gray-500">{cfg.pickedGenes.length} picked{cfg.pickedGenes.length ? `: ${cfg.pickedGenes.slice(0, 6).join(', ')}${cfg.pickedGenes.length > 6 ? '…' : ''}` : ''}</span>
          </div>
          <div className="flex flex-wrap gap-1 max-h-24 overflow-y-auto">
            {geneNames.filter(n => n.toLowerCase().includes(geneFilter.toLowerCase())).slice(0, 200).map(n => (
              <label key={n} className="flex items-center gap-1 rounded border border-gray-200 dark:border-white/10 px-1.5 py-0.5">
                <input type="checkbox" data-testid={`sr-pick-${n}`} checked={cfg.pickedGenes.includes(n)}
                  onChange={e => setCfg({ pickedGenes: e.target.checked ? [...cfg.pickedGenes, n] : cfg.pickedGenes.filter(x => x !== n) })} />{n}</label>))}
            {!geneNames.length && <span className="text-gray-500">No genes in view: load an annotation, or use a TSS/TES table.</span>}
          </div>
        </div>)}

      <section className="rounded-fb border border-gray-200 dark:border-white/10 bg-white dark:bg-white/[0.02] p-3" data-testid="sr-rules">
        <div className="flex flex-wrap items-center gap-2 mb-2">
          <h3 className="text-sm font-semibold">Rule set</h3>
          <input data-testid="sr-rules-name" value={rules.name} onChange={e => setRules({ ...rules, name: e.target.value })} className="input-tool text-xs w-56" />
          <div className="ml-auto flex items-center gap-1">
            <input data-testid="sr-rules-path" value={cfg.path} onChange={e => setCfg({ path: e.target.value })} placeholder="path/to/rules.staterules.json" className="input-tool text-xs w-64" />
            <AnalysisButton data-testid="sr-load" disabled={!cfg.path.trim()} onClick={() => void doLoad()}>Load</AnalysisButton>
            <AnalysisButton data-testid="sr-save" disabled={!cfg.path.trim()} onClick={() => void doSave()}>Save</AnalysisButton>
          </div>
        </div>
        <table className="w-full text-xs">
          <thead><tr className="text-left text-gray-500"><th className="font-medium py-1 w-6"></th><th className="font-medium">State</th><th className="font-medium">Condition</th><th></th></tr></thead>
          <tbody>
            {rules.states.map(s => (
              <tr key={s.id} data-testid="sr-state-row" data-state={s.id} className={`border-t border-gray-100 dark:border-white/5 ${cfg.editing === s.id ? 'bg-amber-50/60 dark:bg-amber-900/10' : ''}`}>
                <td className="py-1"><input type="checkbox" title="Enabled" data-testid="sr-state-enabled" checked={s.enabled} onChange={e => updateState({ ...s, enabled: e.target.checked })} /></td>
                <td className="py-1 font-medium whitespace-nowrap"><span className="inline-block h-2.5 w-2.5 rounded-sm mr-1.5 align-middle" style={{ background: s.colour }} />{s.label}
                  <span className="ml-1 text-[10px] text-gray-400 font-normal">st_{s.id}</span></td>
                <td className="py-1 text-gray-600 dark:text-gray-300">{describeState(s, rules)}</td>
                <td className="py-1 text-right whitespace-nowrap">
                  <button type="button" data-testid="sr-state-edit" className="text-indigo-600 hover:underline mr-2" onClick={() => setCfg({ editing: cfg.editing === s.id ? null : s.id })}>{cfg.editing === s.id ? 'Done' : 'Edit'}</button>
                  <button type="button" data-testid="sr-state-duplicate" className="text-indigo-600 hover:underline mr-2"
                    onClick={() => setRules({ ...rules, states: [...rules.states, { ...s, id: `${s.id}_copy`, label: `${s.label} (copy)` }] })}>Duplicate</button>
                  <button type="button" data-testid="sr-state-delete" className="text-gray-500 hover:text-red-600"
                    onClick={() => setRules({ ...rules, states: rules.states.filter(x => x.id !== s.id) })}>Delete</button>
                </td>
              </tr>))}
          </tbody>
        </table>
        {editing && <StateEditor state={editing} rules={rules} onChange={updateState} />}
        <div className="mt-2 flex items-center gap-2">
          <AnalysisButton data-testid="sr-add-state" onClick={() => { const s = newState(rules); setCfg({ rules: normalizeRuleSet({ ...rules, states: [...rules.states, s] }), editing: s.id }); }}>+ Add state</AnalysisButton>
          <span className="text-[10.5px] text-gray-500">Rule sets are your files (JSON). The built-in example is illustrative, not tuned to any data.</span>
        </div>
      </section>

      {message && <div data-testid="sr-message" className={`text-[11px] ${message.tone === 'error' ? 'text-red-600' : 'text-gray-600 dark:text-gray-300'}`}>{message.text}</div>}

      {run && (
        <section className="rounded-fb border border-gray-200 dark:border-white/10 bg-white dark:bg-white/[0.02] p-3" data-testid="sr-results">
          <div className="flex items-center gap-2 mb-2">
            <h3 className="text-sm font-semibold">Share of reads in each state</h3>
            <span className="text-gray-500">{run.chrom}:{run.start.toLocaleString()}-{run.end.toLocaleString()} · {run.readCount.toLocaleString()} reads · {run.rules.name}</span>
            {run.clipped && Object.keys(run.clipped).length > 0 && <span data-testid="sr-clipped" className="text-[10.5px] text-amber-700"
              title="These reads' source keeps no whole span for a call the labelled region cuts, so that call was evaluated as cut (its size and centre within the region). Every other call is read whole.">{Object.entries(run.clipped).map(([d, n]) => `${dsLabel(d)}: ${n.toLocaleString()} read${n === 1 ? '' : 's'} evaluated on a clipped call`).join(' · ')}</span>}
            {Object.keys(run.truncated).length > 0 && <span data-testid="sr-truncated" className="text-[10.5px] text-amber-700"
              title="Each dataset is read up to 20,000 reads per labelling (in read-name order)">{Object.entries(run.truncated).map(([d, n]) => `${dsLabel(d)}: first 20,000 of ${n.toLocaleString()} reads`).join(' · ')}</span>}
            {otherFilters && <span data-testid="sr-other-read-filters" className="text-[10.5px] text-amber-700 dark:text-amber-300"
              title="State rules read the reads the view showed when it ran. The read filters (Min footprints and the others) have changed since.">
              Read with the earlier read filters: Run again for the reads shown now</span>}
            <span data-testid="sr-engine-check" data-check={run.engineCheck ?? ''} className="ml-auto text-[10.5px] text-gray-500"
              title="The server labelled the same reads with the Python engine">{run.engineCheck === 'equal' ? 'Python engine: same table ✓' : run.engineCheck === 'differs' ? 'Python engine: tables differ' : ''}</span>
          </div>
          <table className="w-full text-xs" data-testid="sr-table">
            <thead><tr className="text-left text-gray-500">
              <th className="font-medium py-1">Anchor</th><th className="font-medium">State</th>
              {run.datasets.map(d => <th key={d} className="font-medium">{dsLabel(d)} <span className="font-normal text-gray-400">share [95% CI] · reads</span></th>)}
              <th></th></tr></thead>
            <tbody>
              {run.anchors.flatMap(a => run.rules.states.filter(s => s.enabled).map(s => {
                const per = tableByRow.get(`${a.id}\u0001${s.id}`);
                return (
                  <tr key={`${a.id}:${s.id}`} data-testid="sr-result-row" data-anchor={a.id} data-state={s.id} className="border-t border-gray-100 dark:border-white/5">
                    <td className="py-1 whitespace-nowrap">{a.label}<span className="ml-1 text-gray-400">{a.strand}</span></td>
                    <td className="py-1 whitespace-nowrap"><span className="inline-block h-2.5 w-2.5 rounded-sm mr-1.5 align-middle" style={{ background: s.colour }} />{s.label}</td>
                    {run.datasets.map((d, i) => {
                      const r = per?.get(d);
                      return (
                        <td key={d} className="py-1" data-testid="sr-cell" data-dataset={d} data-k={r?.k ?? 0} data-n={r?.n ?? 0}>
                          <div className="flex items-center gap-1.5">
                            <div className="h-1.5 w-20 rounded bg-gray-100 dark:bg-white/10 overflow-hidden">
                              <div className="h-full" style={{ width: pct(r?.share ?? 0, 2), background: i % 2 ? '#ef4444' : '#3b82f6' }} /></div>
                            <span className="tabular-nums w-10">{pct(r?.share)}</span>
                            <span className="tabular-nums text-gray-400">{r?.n ? `[${pct(r.lo)}–${pct(r.hi)}] · ${r.k}/${r.n}` : 'not evaluable'}</span>
                          </div>
                        </td>);
                    })}
                    <td className="py-1 text-right">
                      <button type="button" data-testid="sr-select" disabled={isSelected(a.id, s.id) || !run.datasets.some(d => (per?.get(d)?.n ?? 0) > 0)} onClick={() => selectState(a, s.id)}
                        className="text-indigo-600 hover:underline disabled:text-gray-400 disabled:no-underline">{isSelected(a.id, s.id) ? 'Selected' : 'Select'}</button></td>
                  </tr>);
              }))}
            </tbody>
          </table>
          <div className="mt-2 flex items-center gap-3 text-[11px]">
            <span className="text-gray-500">Select adds a state at an anchor to the selection (Combinations, Associate, Differential).{run.layers && Object.keys(run.layers).length ? ' State layers st_<id> are on the reads (Tracks).' : ''}</span>
            <button type="button" data-testid="sr-export-tsv" className="ml-auto text-indigo-600 hover:underline"
              onClick={() => downloadTextFile(statesTsv(run.table, { chrom: run.chrom, reads: [], anchors: run.anchors, datasets: run.datasets }, run.rules), 'state_rules.tsv', 'text/tab-separated-values')}>Export TSV</button>
          </div>
        </section>)}

      {run && run.anchors.length >= 2 && <JointCard run={run} dsLabel={dsLabel} />}
    </div>
  );
}

function JointCard({ run, dsLabel }: { run: StateRun; dsLabel: (id: string) => string }) {
  const setCfg = useBrowserStore(s => s.setStateRules);
  const [a, setA] = useState(run.joint?.a ?? run.anchors[0].id);
  const [b, setB] = useState(run.joint?.b ?? run.anchors[1].id);
  const [busy, setBusy] = useState(false);
  const rows = run.joint && run.joint.a === a && run.joint.b === b ? run.joint.rows : null;
  const label = (id: string) => run.anchors.find(x => x.id === id)?.label ?? id;
  async function recompute(na: string, nb: string) {
    setA(na); setB(nb);
    const last = stateRunInputFor(run.at);   // this run's own input only (a restored session's run has none here)
    if (!last || na === nb) return;
    setBusy(true);
    const rowsNow = labelReads(last.input, last.rules);
    setCfg(c => ({ lastRun: c.lastRun && c.lastRun.at === run.at ? { ...c.lastRun, joint: { a: na, b: nb, rows: jointStates(rowsNow, na, nb, last.input, last.rules) } } : c.lastRun }));
    setBusy(false);
  }
  return (
    <section className="rounded-fb border border-gray-200 dark:border-white/10 bg-white dark:bg-white/[0.02] p-3" data-testid="sr-joint">
      <div className="flex flex-wrap items-center gap-2 mb-2">
        <h3 className="text-sm font-semibold">Joint states at two anchors</h3>
        <select data-testid="sr-joint-a" value={a} onChange={e => void recompute(e.target.value, b)} className="input-tool text-xs">{run.anchors.map(x => <option key={x.id} value={x.id}>{x.label}</option>)}</select>
        <span>and</span>
        <select data-testid="sr-joint-b" value={b} onChange={e => void recompute(a, e.target.value)} className="input-tool text-xs">{run.anchors.map(x => <option key={x.id} value={x.id}>{x.label}</option>)}</select>
        <span className="text-gray-500">reads evaluated at both · (?) = a state not evaluable there</span>
      </div>
      {!rows ? <div className="text-gray-500">{busy ? 'Counting…' : a === b ? 'Pick two different anchors.' : 'Run again to count these anchors.'}</div> : (
        <table className="w-full text-xs" data-testid="sr-joint-table">
          <thead><tr className="text-left text-gray-500"><th className="font-medium py-1">At {label(a)}</th><th className="font-medium">At {label(b)}</th>
            {run.datasets.map(d => <th key={d} className="font-medium text-right">{dsLabel(d)}</th>)}<th className="font-medium text-right">All</th></tr></thead>
          <tbody>{rows.slice(0, 40).map(r => (
            <tr key={r.key} data-testid="sr-joint-row" className="border-t border-gray-100 dark:border-white/5">
              <td className="py-1">{jointLabel(r.a, run.rules)}</td><td className="py-1">{jointLabel(r.b, run.rules)}</td>
              {run.datasets.map(d => <td key={d} className="py-1 text-right tabular-nums">{r.perDataset[d] ?? 0}</td>)}
              <td className="py-1 text-right tabular-nums">{r.total}</td></tr>))}</tbody>
        </table>)}
    </section>
  );
}
