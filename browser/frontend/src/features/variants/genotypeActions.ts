/**
 * The one genotype action (3.2.1 V5, design §1.6 "Group in this panel" / "Split by allele vs split by SV"): every way
 * the reads are grouped or split by genotype runs `runGenotypeAction`:
 *
 * - Variants › Genotype's Group in this panel · Split into panels… · Select reads · Keep only · Clear;
 * - the SNP selection's Split / Group (Find, the classic SNPs tab), Combinations' and the SV combo bar's buttons;
 * - the SV row menu's Group / Split by this SV, the toolbar feature chip's SV buttons (`feature-sv-group`,
 *   `feature-split-panels`), Find's row Group / Split, the lens's "Group in this panel by this insertion";
 * - the graph Carriers submenu (select / keep / split by carrier) and inspector buttons;
 * - the Difference inspector's Split by carrier.
 *
 * The groups come from one engine (`POST /api/variants/genotype`, genotypeModel.ts); the one-variant carriers /
 * non-carriers case keeps its source's applier, so nothing a split carries is lost: the SV split's live rule (insert
 * expanded on carrier panels, refresh on navigation), the graph split's haplotype copies with the host shown, and the
 * Difference inspector's frozen target and molecule memberships.
 */
import { useRef } from 'react';
import { create } from 'zustand';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import type { FeatureRef } from '../../stores/featureStore';
import { explicitReadFilterQuery } from '../../utils/signalFilters';
import { spanningView, variantStatesPolicyKey } from '../../api/features';
import type { SplitGrouping } from '../../utils/splitPanels';
import { splitBySv, splitIntoPanelsBySv, type SvSplitTarget } from '../../utils/svAlleleSplit';
import type { AlleleGrouping, Snp, SnpParams } from './api';
import { groupInPanel } from './variantSplit';
import { svComboPanel } from './svFeatures';
import { displayedReadIds, selectedExpandedSplitPanel, splitCohortSelected, svScanTarget, variantScanTarget } from './scanTarget';
import {
  asAlleleGrouping, effectivePolicy, engineRef, fetchGenotype, genotypeInputs, groupKey, inputProblem, inputsTitle, snpChromProblem,
  pooledSplitGrouping, type GenotypeInput, type GenotypeOptions, type GenotypeResult, type GenotypeSource,
} from './genotypeModel';
import { scanFor, useVariantsStore, variantsPanelState, normalizeVariantsState, type EvidencePolicy } from './variantsState';
import { workspaceSettingsKeyNow } from './workspaceSettingsKey';

export type GenotypeAction = 'group' | 'split' | 'select' | 'keep' | 'clear';
export type GenotypeOrigin = 'genotype' | 'snps' | 'combos' | 'sv-combo' | 'chip' | 'sv-row' | 'sv-track' | 'find' | 'lens'
  | 'graph-carriers' | 'difference';

export const ORIGIN_LABELS: Record<GenotypeOrigin, string> = {
  genotype: 'Genotype', snps: 'SNP selection', combos: 'Genotype groups', 'sv-combo': 'SV combination', chip: 'Feature chip',
  'sv-row': 'SV row menu', 'sv-track': 'SV row menu', find: 'Find row', lens: 'Insertion lens', 'graph-carriers': 'Graph carriers',
  difference: 'Difference inspector',
};

/** A one-variant carriers / non-carriers case, run by its source's own applier. */
export type OneVariant =
  | { kind: 'sv'; target: SvSplitTarget; sv: { t: 'D' | 'I'; ref: number; len: number; end?: number }; panelId?: string }
  | { kind: 'graph'; run: (action: 'select' | 'add' | 'select-non' | 'filter' | 'filter-non' | 'clear' | 'split') => Promise<string | null>; carrierAction?: 'select' | 'add' | 'select-non' | 'filter' | 'filter-non' | 'clear' | 'split' }
  | { kind: 'difference'; apply: () => unknown };

export interface GenotypeActionInput {
  /** The read population the request was asked under (readPopulationNow), when an earlier step (the classic
   *  /api/variants/alleles read) already began it: a change since is refused, not applied (Codex 321 r1 #15). */
  population?: ReadPopulation;
  action: GenotypeAction;
  origin: GenotypeOrigin;
  /** The variants (the one selection's refs, or the menu's own variant). */
  refs?: readonly FeatureRef[];
  /** SNPs by id (the SNP channel's selection). */
  snpIds?: readonly string[];
  /** Each SNP tick's chromosomes (variants.selectedOn, Codex audit 63 m1 #5). */
  snpChroms?: Readonly<Record<string, readonly string[]>>;
  /** The one-variant case's own applier. */
  one?: OneVariant;
  /** The engine's options (default: Variants › Genotype's). */
  options?: Partial<GenotypeOptions>;
  source?: GenotypeSource;
  policy?: EvidencePolicy;
  /** Where the reads are read: the datasets (default: the refs' own, else every open read panel's) and the view. */
  datasets?: string[];
  view?: { chrom: string; start: number; end: number; readIds?: Record<string, string[]>; genome?: string };
  /** The panel "Group in this panel" groups (default: each dataset's own read panel). */
  panelFor?: (datasetId: string) => string | undefined;
  /** Groups an action applies to (Select reads / Keep only / Split ticked rows), by group key; default: every genotype group. */
  groupKeys?: readonly string[];
  /** A result already computed for these inputs (the Genotype tab's table). */
  result?: GenotypeResult;
  /** A grouping already read from /api/variants/alleles (the classic Combinations tab's own request). */
  grouping?: AlleleGrouping;
  title?: string;
  params?: SnpParams;
  snps?: readonly Snp[];
  signal?: AbortSignal;
}

// ---------------------------------------------------------------- activity and the split dialog
export interface GenotypeSplitRequest { split: SplitGrouping; title: string; snps?: readonly Snp[]; datasetId: string; ticked?: string[] }
export interface GenotypeActivity { origin: GenotypeOrigin; action: GenotypeAction; title: string; at: number; message: string | null }

export const useGenotypeStore = create<{
  last: GenotypeActivity | null;
  /** The pooled split's dialog (GenotypeSplitHost). */
  pending: GenotypeSplitRequest | null;
  /** Split dialog hosts the Variants panel mounted (GenotypeSplitHost). */
  panelHosts: number;
  /** The Genotype tab's last table (its request key and the engine's result). */
  table: { key: string; res: GenotypeResult } | null;
  /** What Select reads / Keep only changed, for Clear. */
  applied: { selection: string[]; filter: Record<string, { ids: Set<string> | null; source: unknown }> };
  note: (a: GenotypeActivity) => void;
  open: (p: GenotypeSplitRequest) => void;
  close: () => void;
}>(set => ({
  last: null, pending: null, panelHosts: 0, table: null, applied: { selection: [], filter: {} },
  note: last => set({ last }),
  open: pending => set({ pending }),
  close: () => set({ pending: null }),
}));

export const GENOTYPE_FILTER_TARGET = 'variants-genotype';

const keyOf = (p: { stateKey?: string | null; datasetId?: string | null; id: string }) => p.stateKey ?? p.datasetId ?? p.id;

function datasetPanels(datasetId: string) {
  return useBrowserStore.getState().panels.filter(p => p.contentType === 'dataset' && p.datasetId === datasetId);
}

/** The datasets with an open read panel (the pool), in panel order. */
export function openReadDatasets(genome: string | null = null): string[] {
  // (on one reference: the main genome's, or a panel's own; Find pools the same, Codex audit 63 D-14)
  return [...new Set(useBrowserStore.getState().panels
    .filter(p => p.contentType === 'dataset' && p.datasetId && !p.readSubset && !p.altAllele && (p.genome || null) === (genome || null))
    .map(p => p.datasetId!))];
}

/** The reference a dataset's variants are read on (its selected panel's own genome, else the main one: null), as Find
 *  and the Variants panel scope their pool (Codex audit 63 D-14). */
export function variantGenome(datasetId: string | null | undefined): string | null {
  return datasetId ? svScanTarget(useBrowserStore.getState(), datasetId).genome ?? null : null;
}

/** Read names per dataset of the given groups (all genotype groups when none are named). */
export function readsOfGroups(res: GenotypeResult, keys?: readonly string[]): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const d of res.datasets) {
    const want = new Set(d.groups.filter(g => (keys?.length ? keys.includes(groupKey(g)) : g.kind === 'combo')).map(g => g.id));
    out[d.dataset_id] = Object.entries(d.assignments ?? {}).filter(([, gid]) => want.has(gid)).map(([read]) => read);
  }
  return out;
}

/** The view and read scope Genotype reads its groups in: a lone dataset's own panel (a split panel's source, its genome),
 *  else the main view with each dataset's read scope. Compare reads the same (Codex audit 63 D-12). */
/** A revision of every input genotypeReadScope reads besides panels and the view: filters, cluster selection and focus,
 *  the selected panels, navigation mode and split panels' reads (Codex audit 63 G3 #15: a filter or cluster change left
 *  Genotype and Compare on the old cohort). Subscribe to it wherever a memo derives from genotypeReadScope. */
export function useReadCohortRevision(): string {
  const b = useBrowserStore(useShallow(s => [s.filteredReadIds, s.clusterAssignments, s.selectedClusters, s.clusterFocus, s.selectedDatasets, s.navigationMode]));
  const split = useSplitPanelStore(s => s.reads);
  const excluded = useReadActionsStore(s => s.excludedReadIds);   // (Hide read: G4 #3)
  const ids = useRef(new WeakMap<object, number>());
  const n = useRef(0);
  const tag = (o: unknown) => {
    if (o === null || typeof o !== 'object') return String(o);
    let v = ids.current.get(o as object);
    if (v === undefined) { v = ++n.current; ids.current.set(o as object, v); }
    return String(v);
  };
  return [...b, split, excluded].map(tag).join(':');
}

export function genotypeReadScope(datasets: readonly string[], genome: string | null = null): { chrom: string; start: number; end: number; readIds?: Record<string, string[]>; genome?: string } {
  const s = useBrowserStore.getState();
  if (genome && datasets.length > 1) {
    // A pool on a panel's own reference: that panel's view and coordinates, never the main genome's (D-14).
    const t0 = variantScanTarget(s, datasets[0]);
    const readIds: Record<string, string[]> = {};
    for (const ds of datasets) {
      const ids = displayedReadIds(s, ds); // (as Find: G7 #5 / G8 #1)
      if (ids) readIds[ds] = ids;
    }
    return { chrom: t0.chrom, start: Math.floor(t0.start), end: Math.ceil(t0.end), genome, ...(Object.keys(readIds).length ? { readIds } : {}) };
  }
  if (datasets.length === 1) {
    const t = variantScanTarget(s, datasets[0], svComboPanel(datasets[0])?.id);
    // (a split panel selected: the split's source locus, with exactly that panel's reads, as Find and Inspect)
    const ids = splitCohortSelected(s, datasets[0]) ? displayedReadIds(s, datasets[0]) : t.readIds;   // (G9 #7: Carriers only too)
    return { chrom: t.chrom, start: t.start, end: t.end, ...(ids ? { readIds: { [datasets[0]]: ids } } : {}),
      ...(t.genome ? { genome: t.genome } : {}) };
  }
  const readIds: Record<string, string[]> = {};
  for (const ds of datasets) {
    const ids = displayedReadIds(s, ds); // (as Find: G7 #5 / G8 #1)
    if (ids) readIds[ds] = ids;
  }
  return { chrom: s.chrom, start: Math.floor(s.start), end: Math.ceil(s.end), ...(Object.keys(readIds).length ? { readIds } : {}) };
}

// ---------------------------------------------------------------- the action
/** The engine's request for an action's inputs. */
export function engineInputs(input: GenotypeActionInput): GenotypeInput[] {
  const snps = input.snps ?? [];
  return genotypeInputs(input.refs ?? [], input.snpIds ?? [], id => {
    const s = snps.find(x => x.id === id);
    return s ? `${s.alleles.join('/')} @ ${(s.pos + 1).toLocaleString()}` : id;
  }, undefined, input.snpChroms);
}

function defaultDatasets(inputs: readonly GenotypeInput[]): string[] {
  const own = [...new Set(inputs.flatMap(i => (i.kind === 'sv' && i.datasetId ? [i.datasetId] : i.ref?.hubHit?.datasets ?? [])))];
  if (!own.length) return openReadDatasets();
  // (the refs' own datasets on the first one's reference: never two references' coordinates pooled, D-14)
  const genome = variantGenome(own[0]);
  return own.filter(d => useBrowserStore.getState().datasets.some(x => x.id === d) && variantGenome(d) === genome);
}

/** The groups for an action's inputs (the engine), or why not. */
export async function genotypeResult(input: GenotypeActionInput): Promise<GenotypeResult | string> {
  if (input.result) return input.result;
  const inputs = engineInputs(input);
  const panel = normalizeVariantsState(variantsPanelState());
  const source = input.source ?? 'selected';
  if (source === 'selected') {
    const problem = inputProblem(inputs);
    if (problem) return problem;
  }
  const s = useBrowserStore.getState();
  const view = input.view ?? { chrom: s.chrom, start: s.start, end: s.end };
  if (source === 'selected') {
    // (Codex audit 63 D-6: a SNP is read on the view's chromosome; one of another chromosome is never read here.)
    const elsewhere = snpChromProblem(inputs, view.chrom);
    if (elsewhere) return elsewhere;
  }
  const datasets = input.datasets ?? defaultDatasets(inputs);
  if (!datasets.length) return 'Open a read panel first.';
  const { genotypeOptions } = await import('./genotypeModel');
  const options = { ...genotypeOptions(variantsPanelState()), ...(input.options ?? {}) };
  const snps = input.snps ?? scanFor(datasets[0], useVariantsStore.getState(), variantsPanelState())?.snps ?? [];
  return fetchGenotype({
    chrom: view.chrom, start: view.start, end: view.end, datasets, source, options,
    refs: inputs.map(i => engineRef(i, snps)), policy: effectivePolicy(input.policy ?? panel.policy),
    params: input.params ?? panel.params, readIds: view.readIds, genome: view.genome,
  }, input.signal);
}

/** One allele grouping (one dataset, /api/variants/alleles) as the engine's result. */
export function resultFromGrouping(g: AlleleGrouping): GenotypeResult {
  const d = { ...g, engine: 'alleles' as const, notes: [] as string[] };
  const total = g.groups.reduce((n, x) => n + x.count, 0);
  return { source: 'selected', policy: normalizeVariantsState(variantsPanelState()).policy, columns: g.columns ?? [], region: g.region,
    datasets: [d], notes: [], table: g.groups.map(x => ({ key: groupKey(x), label: x.label, kind: x.kind, alleles: x.alleles.map(String),
      counts: { [g.dataset_id]: x.count }, shares: { [g.dataset_id]: total ? x.count / total : null } })) };
}

/** What an action did: `ok` false with why, or true with its notice (null when the result shows itself: a dialog). */
export interface GenotypeOutcome { ok: boolean; message: string | null; /** A request's own error (the source's words). */ error?: string }

/** The displayed read population a grouping is read under, by identity: every read filter (Max gap included), Hide
 *  read, panel and split subsets, clusters, the Spanning view and the variant evidence policy. */
export type ReadPopulation = readonly unknown[];
export function readPopulationNow(datasets?: readonly string[], genome: string | null = null): ReadPopulation {
  const b = useBrowserStore.getState();
  return [b.filteredReadIds, b.clusterAssignments, b.selectedClusters, b.clusterFocus, b.selectedDatasets, b.navigationMode,
    useSplitPanelStore.getState().reads, useReadActionsStore.getState().excludedReadIds, explicitReadFilterQuery(),
    JSON.stringify(spanningView().view ?? null), variantStatesPolicyKey(), workspaceSettingsKeyNow(),
    // (the action's own resolved view and read subsets: an independently navigated panel moving is another
    // population; Codex 321 r2 #13)
    datasets?.length ? JSON.stringify(genotypeReadScope(datasets, genome)) : null];
}
export const samePopulation = (a: ReadPopulation, b: ReadPopulation): boolean => a.length === b.length && a.every((x, i) => x === b[i]);
export const POPULATION_CHANGED = 'the displayed reads or read settings changed while it ran (nothing applied): run it again';

/** Run the one action. */
export async function runGenotypeAction(input: GenotypeActionInput): Promise<GenotypeOutcome> {
  const scopeOf = () => readPopulationNow(input.datasets, input.view?.genome ?? null);
  const asked = input.population ?? scopeOf();
  const title = input.title ?? inputsTitle(engineInputs(input));
  const note = (ok: boolean, message: string | null): GenotypeOutcome => {
    useGenotypeStore.getState().note({ origin: input.origin, action: input.action, title, at: Date.now(), message });
    return { ok, message };
  };
  try {
    if (input.action === 'clear') return note(true, clearGenotypeAction(input.one));
    if (input.one) {
      const out = await runOneVariant(input.one, input.action);
      return note(out.ok, out.message);
    }
    const res = input.grouping ? resultFromGrouping(input.grouping) : await genotypeResult(input);
    if (typeof res === 'string') return note(false, res);
    if (!samePopulation(asked, scopeOf())) return note(false, POPULATION_CHANGED);
    const out = applyResult(res, input, title);
    return note(out.ok, out.message);
  } catch (e) {
    const error = String((e as Error)?.message ?? e).replace(/^API error \d+: /, '');
    return { ...note(false, `Could not ${input.action === 'split' ? 'split' : 'group'} the reads by ${title}: ${error}`), error };
  }
}

async function runOneVariant(one: OneVariant, action: GenotypeAction): Promise<GenotypeOutcome> {
  if (one.kind === 'graph') {
    const mapped = one.carrierAction ?? (action === 'select' ? 'select' : action === 'keep' ? 'filter' : action === 'split' ? 'split' : 'select');
    const message = await one.run(mapped);
    return { ok: message == null, message };
  }
  if (one.kind === 'difference') {
    await one.apply();
    return { ok: true, message: null };
  }
  if (action === 'split' && one.panelId) {
    await splitIntoPanelsBySv(one.target, one.sv, one.panelId);
    return { ok: true, message: null };
  }
  const def = await splitBySv(one.target, one.sv);
  if (action === 'split') {
    // A split with no panel named: the reads' panel splits into one panel per allele (the SV row menu's request).
    const p = datasetPanels(one.target.datasetId).find(x => keyOf(x) === one.target.stateKey);
    if (p) useSplitPanelStore.getState().request({ kind: 'frozen', panelId: p.id, title: def.label }, [p.id]);
    return { ok: true, message: null };
  }
  return { ok: true, message: `Grouped by ${def.label}: ${def.counts[0].toLocaleString()} carriers, ${def.counts[1].toLocaleString()} reference, ${def.counts[2].toLocaleString()} not informative (all reads in view).` };
}

function applyResult(res: GenotypeResult, input: GenotypeActionInput, title: string): GenotypeOutcome {
  const live = res.datasets.filter(d => d.engine && d.groups.some(g => g.kind === 'combo' && g.count > 0));
  if (!live.length) {
    const why = res.datasets.flatMap(d => d.notes).find(Boolean);
    const partial = input.options?.requireAll === false;
    return { ok: false, message: why ?? `No read is informative at all of ${title} in this view${partial ? '' : ' (untick Require calls at all selected to group reads that see some of them)'}.` };
  }
  if (input.action === 'group') {
    const shown: string[] = [];
    for (const d of live) {
      const grouping = asAlleleGrouping(res, d);
      const panels = useBrowserStore.getState().panels;
      const own = input.panelFor?.(d.dataset_id);
      const panel = (own ? panels.find(p => p.id === own) : undefined)
        ?? panels.find(p => p.contentType === 'dataset' && p.datasetId === d.dataset_id && !p.readSubset && !p.collapsed)
        ?? panels.find(p => p.contentType === 'dataset' && p.datasetId === d.dataset_id);
      if (!panel) continue;
      if (panel.collapsedBySplitGroup) return { ok: false, message: 'The reads are split into panels: close the split to group them in one panel, or use Split into panels.' };
      groupInPanel(grouping, d.dataset_id, keyOf(panel), title);
      shown.push(d.groups.filter(g => g.count > 0).map(g => `${g.label} ${g.count.toLocaleString()}`).join(', '));
    }
    if (!shown.length) return { ok: false, message: 'Open a read panel of this dataset first.' };
    return { ok: true, message: `Grouped the reads by ${title}: ${shown.join('; ')}.` };
  }
  if (input.action === 'split') {
    const split = pooledSplitGrouping(res, title, input.snps ?? []);
    // The Genotype table's ticked rows open ticked (else the top 4 by reads, as 3.2.0's dialog).
    useGenotypeStore.getState().open({ split, title, snps: input.snps, datasetId: live[0].dataset_id,
      ...(input.groupKeys?.length ? { ticked: [...input.groupKeys] } : {}) });
    return { ok: true, message: null };
  }
  const reads = readsOfGroups(res, input.groupKeys);
  const s = useBrowserStore.getState();
  const applied = useGenotypeStore.getState().applied;
  let n = 0;
  for (const [ds, ids] of Object.entries(reads)) {
    // (and the selected insert-expanded Carriers split from it, a dataset of its own showing these reads: Codex audit 63 G9 #9)
    const expanded = selectedExpandedSplitPanel(s, ds);
    for (const p of [...datasetPanels(ds), ...(expanded ? [expanded] : [])]) {
      const key = keyOf(p);
      if (input.action === 'select') {
        s.setReadSelection(key, new Set(ids));
        if (!applied.selection.includes(key)) applied.selection.push(key);
      } else {
        if (!(key in applied.filter) && s.readFilterSources?.[key]?.target !== GENOTYPE_FILTER_TARGET) {
          applied.filter[key] = { ids: s.filteredReadIds[key] ?? null, source: s.readFilterSources?.[key] ?? null };
        }
        s.setFilteredReadIds(key, new Set(ids), { target: GENOTYPE_FILTER_TARGET, label: `${title}: genotype groups` } as never);
      }
    }
    n += ids.length;
  }
  return { ok: true, message: input.action === 'select' ? `Selected ${n.toLocaleString()} reads of ${title}.` : `Showing only ${n.toLocaleString()} reads of ${title}.` };
}

/** Clear: the Keep only filter and the read selection the action set (other filters stay), and a graph carrier filter. */
export function clearGenotypeAction(one?: OneVariant): string | null {
  if (one?.kind === 'graph') { void one.run('clear'); return null; }
  const s = useBrowserStore.getState();
  const applied = useGenotypeStore.getState().applied;
  for (const [key, prev] of Object.entries(applied.filter)) {
    if (s.readFilterSources?.[key]?.target === GENOTYPE_FILTER_TARGET) s.setFilteredReadIds(key, prev.ids, prev.source as never);
  }
  for (const key of applied.selection) s.setReadSelection(key, new Set());
  useGenotypeStore.setState({ applied: { selection: [], filter: {} } });
  return null;
}

// ---------------------------------------------------------------- the old buttons' entry points
type CarrierAct = 'select' | 'add' | 'select-non' | 'filter' | 'filter-non' | 'clear' | 'split';
const CARRIER_TO_GENOTYPE: Record<CarrierAct, GenotypeAction> = {
  select: 'select', add: 'select', 'select-non': 'select', filter: 'keep', 'filter-non': 'keep', clear: 'clear', split: 'split',
};

/** A graph insertion's Carriers submenu / inspector action (select, keep only, split by carrier, clear): the one
 *  genotype action, whose one-variant case is the graph carrier rule's applier (graphPanel/carriers/actions.ts). */
export async function graphCarrierAction(action: CarrierAct, ref: import('../graphPanel/carriers/api').GraphFeatureRef): Promise<string | null> {
  const { featureLabel, runCarrierAction } = await import('../graphPanel/carriers/actions');
  const out = await runGenotypeAction({ action: CARRIER_TO_GENOTYPE[action], origin: 'graph-carriers', title: featureLabel(ref),
    one: { kind: 'graph', carrierAction: action, run: a => runCarrierAction(a, ref) } });
  if (out.error !== undefined) throw new Error(out.error);
  return out.message;
}

/** One native SV's Group in this panel / Split into panels… (the SV row menu, Find's row, the lens, the classic SVs
 *  tab): the one genotype action, whose one-variant case is the SV split (/api/sv/split: carriers, reference, not
 *  informative; an insertion's carriers can open expanded). */
export async function svAlleleAction(action: 'group' | 'split', origin: GenotypeOrigin, target: SvSplitTarget,
  sv: { t: 'D' | 'I'; ref: number; len: number; end?: number }, panelId?: string): Promise<GenotypeOutcome> {
  const name = `${sv.t === 'I' ? 'INS' : 'DEL'} ${sv.len.toLocaleString()} bp`;
  return runGenotypeAction({ action, origin, title: name, one: { kind: 'sv', target, sv: { t: sv.t, ref: sv.ref, len: sv.len, ...(sv.end != null ? { end: sv.end } : {}) }, panelId } });
}

/** The Difference inspector's Split by carrier (a frozen target with its molecule memberships), and the lens's on a
 *  lifted dataset: the one genotype action applying the inspector's own split. */
export async function differenceCarrierAction(origin: GenotypeOrigin, title: string, apply: () => unknown): Promise<GenotypeOutcome> {
  return runGenotypeAction({ action: 'group', origin, title, one: { kind: 'difference', apply } });
}
