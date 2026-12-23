/**
 * The Variants panel's state.
 *
 * What it shows and found lives on its PanelConfig (`variants`), so undo, autosave and session files carry it: the
 * tab, the scan settings, the selected SNPs, and the last scan and combination results (trimmed: no read names; the
 * server re-reads those from its cache or the BAM). The full results of this session's scans are kept here too
 * (`useVariantsStore`), by scan key, for the SNP channel above the reads and the tabs.
 */
import { create } from 'zustand';
import { useMemo } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import {
  DEFAULT_SNP_PARAMS, type AlleleGrouping, type AlleleSource, type Snp, type SnpParams, type SnpScan,
} from './api';
import type { FeatureRef } from '../../stores/featureStore';
import { canonicalChrom, DEFAULT_EVIDENCE_POLICY, normalizeEvidencePolicy, type EvidencePolicy } from './variantIdentity';
import { migrateSnpIds, snpIdInserted, snpIdNames } from './variantRefIdentity';
import { sameChrom } from '../../utils/chromAliases';

export type { EvidencePolicy };
export const VARIANTS_PANEL = 'variants';

/**
 * The tabs (3.2.1, CONTRACT §1): Find (what varies) · Inspect (one variant) · Genotype (split reads) · Compare
 * (carriers). 3.2.0 had SNPs / Combinations / SVs ('lens', 'identify' and 'insertions' were the lens panel's): those
 * values still come from sessions, links and 3.2.0 code paths, and normalizeVariantsState maps each of them.
 */
export type VariantsTab = 'find' | 'inspect' | 'genotype' | 'compare';
export const VARIANTS_TABS: VariantsTab[] = ['find', 'inspect', 'genotype', 'compare'];
export type InspectView = 'reads' | 'graph' | 'sequence' | 'evidence' | 'reads+graph';
export const INSPECT_VIEWS: InspectView[] = ['reads', 'graph', 'sequence', 'evidence', 'reads+graph'];
export type FindKind = 'all' | 'snps' | 'indels' | 'svs' | 'insertions' | 'differences' | 'bubbles';
export const FIND_KINDS: FindKind[] = ['all', 'snps', 'indels', 'svs', 'insertions', 'differences', 'bubbles'];
/** 3.2.0's tab values (and the lens panel's), as sessions and older callers still write them. */
export type LegacyVariantsTab = 'snps' | 'combos' | 'svs' | 'lens' | 'identify' | 'insertions';
/** The classic (3.2.0) layout's tabs (`?variants_classic=1`). */
export type ClassicVariantsTab = 'snps' | 'combos' | 'svs';
export const CLASSIC_VARIANTS_TABS: ClassicVariantsTab[] = ['snps', 'combos', 'svs'];

/** A variant (CONTRACT §2): a FeatureRef of kind sv, var-snp, var-diff or graph-bubble, with its identity key. */
/** `svShape` (3.2.1 r1): an SV ref's replacement geometry (end, ref_len, alt_len), kept in sessions. `aliases` (Codex
 *  r3): the variant's records when the ref was made (source, dataset, haplotype, id), kept in sessions; a saved ref is
 *  resolved by them first (variantRefIdentity.ts). */
export type VariantRef = FeatureRef & { variantKey?: string; svShape?: import('./svFeatures').SvShape;
  aliases?: import('./variantRefIdentity').RefAlias[];
  /** A pooled Find row's hub hit (each dataset's own spec, stateSpec.byDataset) on its SV or SNP tick: Genotype reads
   *  each dataset by it (Codex audit 63 G3 #3). */
  pooledHit?: import('../hub/hubState').HubSelected };

/** Find's kind when nothing says otherwise (V3: All, the pooled table; mock 02). */
export const DEFAULT_FIND_KIND: FindKind = 'all';
export const DEFAULT_INSPECT_VIEW: InspectView = 'reads';

/** Where a legacy tab value lands (design §5.1.3). */
export const LEGACY_TAB_MAP: Readonly<Record<LegacyVariantsTab, { tab: VariantsTab; findKind?: FindKind; view?: InspectView }>> = {
  snps: { tab: 'find', findKind: 'snps' },
  svs: { tab: 'find', findKind: 'svs' },
  insertions: { tab: 'find', findKind: 'insertions' },
  combos: { tab: 'genotype' },
  lens: { tab: 'inspect', view: 'reads' },
  identify: { tab: 'inspect', view: 'sequence' },
};

export interface ComboOptions {
  source: AlleleSource;
  partial: boolean;
  /** Combinations below this fraction of the placed reads (and 3 reads) merge into "Other". */
  minFraction: number;
  autoPhase: boolean;
}

export const DEFAULT_COMBO_OPTIONS: ComboOptions = { source: 'selected', partial: false, minFraction: 0.02, autoPhase: true };

/** A combination result as a session keeps it: the groups, not the reads. */
export type SavedGrouping = Omit<AlleleGrouping, 'assignments'> & { request: ComboOptions & { snps: string[] } };

export interface VariantsPanelState {
  /** 3.2.0's evidence boxes: read into `policy`, and still written beside it for 3.2.0 readers. */
  includePutative?: boolean;
  includeConflicting?: boolean;
  includeAmbiguous?: boolean;
  /** The tab (a legacy value from a session or a 3.2.0 path is mapped by normalizeVariantsState). */
  tab?: VariantsTab | LegacyVariantsTab;
  findKind?: FindKind;
  inspect?: { view: InspectView };
  /** The ONE focused variant (Inspect); the multi-selection stays `selectedFeatures`. */
  focus?: VariantRef;
  /** The one evidence policy: Find, Inspect › Reads (the lens), Genotype and Compare read it. */
  policy?: EvidencePolicy;
  /** V5 owns its shape (the old `combo` options are read into it). */
  genotype?: Record<string, unknown>;
  /** V6 owns its shape. */
  compare?: Record<string, unknown>;
  /** Tabs holding state merged from another panel (session migration), shown with a dot. */
  dots?: VariantsTab[];
  /** The dataset scanned ('' or unset: the first BAM dataset shown). */
  datasetId?: string;
  params?: SnpParams;
  /** Scan the view when it changes (debounced, the previous scan cancelled). */
  autoScan?: boolean;
  /** Table: only calls that pass every filter (both strands, DAF-safe). */
  passingOnly?: boolean;
  selected?: string[];
  /** The chromosomes each SNP tick was made on (Codex audit 63 m1 #5: a SNP id is local, the same id on another
   *  chromosome is another call). A tick without one (a 3.2.0 session) is the shown scan's, as before. */
  selectedOn?: Record<string, string[]>;
  /** The datasets a SNP channel tick was made in, for an insertion id without bases (two datasets' different
   *  insertions share it): the tick is that dataset's row only (Codex audit 63 G4 #11). */
  selectedIn?: Record<string, string[]>;
  combo?: ComboOptions;
  /** Ask before a split opens more panels than this (default 8; never more than 16). */
  splitSoftLimit?: number;
  scan?: SnpScan;
  grouping?: SavedGrouping;
}

const MAX_SAVED_SNPS = 500;

/** A scan as the panel (and so the session) keeps it: at most 500 calls, those that pass first. */
export function trimScan(scan: SnpScan): SnpScan {
  if (scan.snps.length <= MAX_SAVED_SNPS) return scan;
  const passing = scan.snps.filter(s => s.passes);
  const kept = (passing.length >= MAX_SAVED_SNPS ? passing.slice(0, MAX_SAVED_SNPS)
    : [...passing, ...scan.snps.filter(s => !s.passes).slice(0, MAX_SAVED_SNPS - passing.length)])
    .sort((a, b) => a.pos - b.pos);
  return { ...scan, snps: kept };
}

export function saveGrouping(grouping: AlleleGrouping, request: ComboOptions & { snps: string[] }): SavedGrouping {
  const { assignments: _reads, ...rest } = grouping;
  return { ...rest, request };
}

const num = (v: unknown, d: number, lo: number, hi: number) => (typeof v === 'number' && Number.isFinite(v) ? Math.max(lo, Math.min(hi, v)) : d);

export type NormalizedVariantsState = Required<Pick<VariantsPanelState, 'params' | 'autoScan' | 'passingOnly' | 'selected' | 'selectedOn' | 'combo' | 'splitSoftLimit' | 'policy'>>
  & Omit<VariantsPanelState, 'tab' | 'findKind' | 'inspect'> & {
    tab: VariantsTab; findKind: FindKind; inspect: { view: InspectView };
    includePutative: boolean; includeConflicting: boolean; includeAmbiguous: boolean;
    /** The tab the classic (3.2.0) layout shows for this state. */
    classicTab: ClassicVariantsTab;
  };

const isLegacyTab = (t: unknown): t is LegacyVariantsTab => typeof t === 'string' && t in LEGACY_TAB_MAP;

/** The tab, Find kind and Inspect view of a saved state (legacy values mapped; unknown: Find). */
export function variantsPlace(s: Pick<VariantsPanelState, 'tab' | 'findKind' | 'inspect'>): { tab: VariantsTab; findKind: FindKind; view: InspectView } {
  const kind = FIND_KINDS.includes(s.findKind as FindKind) ? s.findKind as FindKind : DEFAULT_FIND_KIND;
  const view = INSPECT_VIEWS.includes(s.inspect?.view as InspectView) ? s.inspect!.view : DEFAULT_INSPECT_VIEW;
  if (isLegacyTab(s.tab)) {
    const m = LEGACY_TAB_MAP[s.tab];
    return { tab: m.tab, findKind: m.findKind ?? kind, view: m.view ?? view };
  }
  return { tab: VARIANTS_TABS.includes(s.tab as VariantsTab) ? s.tab as VariantsTab : 'find', findKind: kind, view };
}

/** The classic layout's tab for a place: Genotype is Combinations, Find › SVs is SVs, the rest SNPs. */
export function classicTabOf(place: { tab: VariantsTab; findKind: FindKind }): ClassicVariantsTab {
  if (place.tab === 'genotype') return 'combos';
  if (place.tab === 'find' && place.findKind === 'svs') return 'svs';
  return 'snps';
}

/**
 * The policy of a saved state: `policy`, with 3.2.0's three boxes over it where they are set (3.2.1 writes both
 * together; a 3.2.0 reader changes only the boxes), else the defaults.
 */
export function policyOf(s: Pick<VariantsPanelState, 'policy' | 'includePutative' | 'includeConflicting' | 'includeAmbiguous'>): EvidencePolicy {
  const legacy = Object.fromEntries(([['includePutative', s.includePutative], ['includeConflicting', s.includeConflicting],
    ['includeAmbiguous', s.includeAmbiguous]] as const).filter(([, v]) => typeof v === 'boolean'));
  return normalizeEvidencePolicy({ ...(s.policy && typeof s.policy === 'object' ? s.policy : {}), ...legacy });
}

/** Panel state from a session or snapshot (any shape), with defaults. */
export function normalizeVariantsState(raw: unknown): NormalizedVariantsState {
  const s = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const p = (s.params && typeof s.params === 'object' ? s.params : {}) as Record<string, unknown>;
  const c = (s.combo && typeof s.combo === 'object' ? s.combo : {}) as Record<string, unknown>;
  const mode = p.mode === 'daf' || p.mode === 'basecall' ? p.mode : 'auto';
  const source = c.source === 'informative' || c.source === 'hp' ? c.source : 'selected';
  const scan = s.scan && typeof s.scan === 'object' && Array.isArray((s.scan as SnpScan).snps) ? s.scan as SnpScan : undefined;
  const grouping = s.grouping && typeof s.grouping === 'object' && Array.isArray((s.grouping as SavedGrouping).groups)
    ? s.grouping as SavedGrouping : undefined;
  const place = variantsPlace(s as VariantsPanelState);
  const policy = policyOf(s as VariantsPanelState);
  const focus = s.focus && typeof s.focus === 'object' && typeof (s.focus as VariantRef).kind === 'string' ? s.focus as VariantRef : undefined;
  const dots = Array.isArray(s.dots) ? (s.dots as unknown[]).filter((t): t is VariantsTab => VARIANTS_TABS.includes(t as VariantsTab)) : undefined;
  return {
    policy,
    includePutative: policy.includePutative,
    includeConflicting: policy.includeConflicting,
    includeAmbiguous: policy.includeAmbiguous,
    tab: place.tab,
    findKind: place.findKind,
    inspect: { view: place.view },
    classicTab: classicTabOf(place),
    ...(focus ? { focus } : {}),
    ...(dots?.length ? { dots } : {}),
    ...(s.genotype && typeof s.genotype === 'object' ? { genotype: s.genotype as Record<string, unknown> } : {}),
    ...(s.compare && typeof s.compare === 'object' ? { compare: s.compare as Record<string, unknown> } : {}),
    datasetId: typeof s.datasetId === 'string' ? s.datasetId : undefined,
    params: {
      min_maf: num(p.min_maf, DEFAULT_SNP_PARAMS.min_maf, 0, 0.5),
      min_depth: Math.round(num(p.min_depth, DEFAULT_SNP_PARAMS.min_depth, 1, 1_000_000)),
      both_strands: typeof p.both_strands === 'boolean' ? p.both_strands : DEFAULT_SNP_PARAMS.both_strands,
      min_bq: Math.round(num(p.min_bq, DEFAULT_SNP_PARAMS.min_bq, 0, 93)),
      min_mapq: Math.round(num(p.min_mapq, DEFAULT_SNP_PARAMS.min_mapq, 0, 255)),
      mode,
    },
    autoScan: typeof s.autoScan === 'boolean' ? s.autoScan : true,
    passingOnly: typeof s.passingOnly === 'boolean' ? s.passingOnly : true,
    selected: Array.isArray(s.selected) ? s.selected.filter((x): x is string => typeof x === 'string') : [],
    // (each tick's chromosomes, Codex audit 63 m1 #5)
    selectedOn: s.selectedOn && typeof s.selectedOn === 'object' ? Object.fromEntries(Object.entries(s.selectedOn)
      .filter(([, v]) => Array.isArray(v)).map(([k, v]) => [k, (v as unknown[]).filter((x): x is string => typeof x === 'string')])) : {},
    ...(s.selectedIn && typeof s.selectedIn === 'object' ? { selectedIn: Object.fromEntries(Object.entries(s.selectedIn)
      .filter(([, v]) => Array.isArray(v)).map(([k, v]) => [k, (v as unknown[]).filter((x): x is string => typeof x === 'string')])) } : {}),
    combo: {
      source,
      partial: typeof c.partial === 'boolean' ? c.partial : DEFAULT_COMBO_OPTIONS.partial,
      minFraction: num(c.minFraction, DEFAULT_COMBO_OPTIONS.minFraction, 0, 0.5),
      autoPhase: typeof c.autoPhase === 'boolean' ? c.autoPhase : DEFAULT_COMBO_OPTIONS.autoPhase,
    },
    splitSoftLimit: Math.round(num(s.splitSoftLimit, 8, 1, 16)),
    ...(scan ? { scan } : {}),
    ...(grouping ? { grouping } : {}),
  };
}

export function variantsPanelState(): VariantsPanelState | undefined {
  return useBrowserStore.getState().panels.find(p => p.contentType === VARIANTS_PANEL)?.variants;
}

export function useVariantsPanelState(): VariantsPanelState | undefined {
  return useBrowserStore(s => s.panels.find(p => p.contentType === VARIANTS_PANEL)?.variants);
}

/** Merge into the Variants panel's state (no undo step of its own: a scan is not an edit). */
export function updateVariantsState(patch: Partial<VariantsPanelState>): void {
  useBrowserStore.setState(s => ({
    panels: s.panels.map(p => {
      if (p.contentType !== VARIANTS_PANEL) return p;
      const prev = (p.variants ?? {}) as VariantsPanelState;
      // A tick list written without its chromosomes: a new tick is the view's chromosome's, a dropped one leaves.
      const on = patch.selected && !('selectedOn' in patch) ? { selectedOn: ticksMovedOn(prev, patch.selected, s.chrom) } : {};
      return { ...p, variants: { ...prev, ...patch, ...on } };
    }),
  }));
}

// ------------------------------------------------------------- SNP ticks by chromosome (Codex audit 63 m1 #5)

type Ticks = Pick<VariantsPanelState, 'selected' | 'selectedOn'>;
const canon = (chrom: string) => canonicalChrom(chrom);

/** The SNP ticks on `chrom` (each tick made there, and every tick of a 3.2.0 session); all with no chromosome. */
export function ticksOn(state: Ticks | undefined, chrom: string | null | undefined): string[] {
  const sel = state?.selected ?? [];
  if (!chrom) return [...sel];
  const c = canon(chrom);
  return sel.filter(id => { const on = state?.selectedOn?.[id]; return !on?.length || on.includes(c); });
}

/** The ticks with those on `chrom` set to `next` (the other chromosomes' kept). */
export function withTicksOn(state: Ticks | undefined, chrom: string | null | undefined, next: readonly string[]): Required<Ticks> {
  const selected = [...(state?.selected ?? [])];
  const on: Record<string, string[]> = { ...(state?.selectedOn ?? {}) };
  if (!chrom) {
    const keep = selected.filter(id => next.includes(id));
    for (const id of Object.keys(on)) if (!next.includes(id)) delete on[id];
    return { selected: [...keep, ...next.filter(id => !keep.includes(id))], selectedOn: on };
  }
  const c = canon(chrom);
  const before = ticksOn(state, chrom);
  for (const id of before) {
    if (next.includes(id)) continue;
    const rest = (on[id] ?? []).filter(x => x !== c);
    if (rest.length) on[id] = rest;
    else { delete on[id]; selected.splice(selected.indexOf(id), 1); }
  }
  for (const id of next) {
    if (before.includes(id)) continue;
    if (!selected.includes(id)) selected.push(id);
    on[id] = [...new Set([...(on[id] ?? []), c])];
  }
  return { selected, selectedOn: on };
}

/** The chromosomes after a tick list written whole (`next`): new ticks on the view's chromosome, dropped ones gone. */
function ticksMovedOn(prev: Ticks, next: readonly string[], viewChrom: string | null | undefined): Record<string, string[]> {
  const on: Record<string, string[]> = {};
  for (const id of next) {
    const had = prev.selectedOn?.[id];
    if (had?.length) on[id] = had;
    else if (!(prev.selected ?? []).includes(id) && viewChrom) on[id] = [canon(viewChrom)];
  }
  return on;
}

/**
 * Show a place in the panel: a tab, Find's kind, Inspect's view. Writes the 3.2.1 values (a legacy tab value is mapped
 * first), so the stored tab never stays legacy once the panel moves.
 */
export function showVariantsPlace(place: { tab: VariantsTab | LegacyVariantsTab; findKind?: FindKind; view?: InspectView },
  extra: Partial<VariantsPanelState> = {}): void {
  const m = isLegacyTab(place.tab) ? LEGACY_TAB_MAP[place.tab] : { tab: place.tab as VariantsTab };
  const findKind = place.findKind ?? m.findKind;
  const view = place.view ?? m.view;
  updateVariantsState({ tab: m.tab, ...(findKind ? { findKind } : {}), ...(view ? { inspect: { view } } : {}), ...extra });
}

/** Change the shared evidence policy (and 3.2.0's three boxes beside it, for 3.2.0 readers). */
export function updateVariantsPolicy(patch: Partial<EvidencePolicy>): void {
  const policy = { ...policyOf(variantsPanelState() ?? {}), ...patch };
  updateVariantsState({
    policy, includePutative: policy.includePutative, includeConflicting: policy.includeConflicting, includeAmbiguous: policy.includeAmbiguous,
  });
}

export { DEFAULT_EVIDENCE_POLICY };

/**
 * The policy a request sends (Find, Inspect, linkage, Genotype's SV bar): the shared policy's tiers, with duplicates and
 * QC-fail reads as the read track's Show duplicates / Show QC-fail reads toggles show them. Those toggles are the only
 * control of the two fields (Evidence ▸ has boxes for the tiers only), and the SNP scans, the lens and the read panels
 * read them, so every count of the panel is of the same reads. The stored `variants.policy` is not changed.
 */
export function effectiveEvidencePolicy(policy: EvidencePolicy, read: { showDuplicateReads?: boolean; showQcFailReads?: boolean }): EvidencePolicy {
  return { ...policy, includeDuplicates: Boolean(read.showDuplicateReads), includeQcFail: Boolean(read.showQcFailReads) };
}

/** effectiveEvidencePolicy of a policy, following the read toggles (a stable object while nothing changes). */
export function useEffectiveEvidencePolicy(policy: EvidencePolicy): EvidencePolicy {
  const dup = useBrowserStore(s => Boolean(s.showDuplicateReads));
  const qc = useBrowserStore(s => Boolean(s.showQcFailReads));
  const key = JSON.stringify(policy);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  return useMemo(() => effectiveEvidencePolicy(policy, { showDuplicateReads: dup, showQcFailReads: qc }), [key, dup, qc]);
}

/** Plain click: this SNP alone (again: none); shift / ctrl / cmd: toggle it in the selection. */
export function nextSnpSelection(selected: readonly string[], id: string, additive: boolean): string[] {
  if (additive) return selected.includes(id) ? selected.filter(x => x !== id) : [...selected, id];
  return selected.length === 1 && selected[0] === id ? [] : [id];
}

/**
 * The SNP table's click (audit VAR-5): plain = this one alone (again: none), Cmd/Ctrl = add or remove it, Shift = the
 * range from the last clicked row (`anchor`) to this one, in the table's order, added to the selection.
 */
export function tableSnpSelection(selected: readonly string[], id: string, mode: 'single' | 'add' | 'range',
  order: readonly string[], anchor: string | null): string[] {
  if (mode === 'add') return nextSnpSelection(selected, id, true);
  if (mode === 'range') {
    const a = anchor ? order.indexOf(anchor) : -1;
    const b = order.indexOf(id);
    if (a < 0 || b < 0) return nextSnpSelection(selected, id, true);
    const range = order.slice(Math.min(a, b), Math.max(a, b) + 1);
    return [...selected, ...range.filter(x => !selected.includes(x))];
  }
  return nextSnpSelection(selected, id, false);
}

/** Tick a SNP on `chrom` (the panel's own chromosome where it shows one; else the view's: Codex audit 63 m1 #5), in
 *  `datasetId` (the channel's dataset: an insertion id without bases is that dataset's, G4 #11). */
export function selectSnp(id: string, additive: boolean, chrom?: string, datasetId?: string): void {
  const state = variantsPanelState();
  if (!state && !useBrowserStore.getState().panels.some(p => p.contentType === VARIANTS_PANEL)) {
    useBrowserStore.getState().openAnalysisPanel(VARIANTS_PANEL);
  }
  const st = variantsPanelState(), on = chrom ?? useBrowserStore.getState().chrom;
  const prevIn = st?.selectedIn ?? {};
  const current = ticksOn(st, on);
  // An insertion id without bases is each dataset's own call (G5 #12): ticked and unticked per dataset, so B's tick
  // never removes A's, and A's never shows in B's channel.
  if (datasetId && sharedSnpId(id)) {
    const was = current.includes(id) ? (prevIn[id]?.length ? prevIn[id] : null) : [];
    const has = was === null || was.includes(datasetId);
    let datasets: string[];
    let ids: string[];
    if (additive) {
      datasets = has ? (was ?? []).filter(d => d !== datasetId) : [...(was ?? []), datasetId];
      ids = datasets.length ? (current.includes(id) ? current : [...current, id]) : current.filter(x => x !== id);
    } else {
      const alone = current.length === 1 && current[0] === id && was !== null && was.length === 1 && was[0] === datasetId;
      datasets = alone ? [] : [datasetId];
      ids = alone ? [] : [id];
    }
    const ticks = withTicksOn(st, on, ids);
    const selectedIn: Record<string, string[]> = Object.fromEntries(Object.entries(prevIn).filter(([k]) => ticks.selected?.includes(k) && k !== id));
    if (datasets.length) selectedIn[id] = datasets;
    updateVariantsState({ ...ticks, selectedIn });
    return;
  }
  const ticks = withTicksOn(st, on, nextSnpSelection(current, id, additive));
  const selectedIn: Record<string, string[]> = Object.fromEntries(Object.entries(prevIn).filter(([k]) => ticks.selected?.includes(k)));
  updateVariantsState({ ...ticks, selectedIn });
}

/** Whether a SNP tick shows in `datasetId`'s channel: an insertion id without bases only in the datasets it was ticked
 *  in (G5 #12); any other id, and a tick that names no dataset (a 3.2.0 session), wherever it is shown. */
export function tickedIn(state: { selectedIn?: Record<string, string[]> } | undefined, id: string, datasetId: string | null | undefined): boolean {
  const ins = state?.selectedIn?.[id];
  return !sharedSnpId(id) || !ins?.length || !datasetId || ins.includes(datasetId);
}

/** An insertion id without bases: two datasets' different insertions can share it (3.2.0 ids). */
export function sharedSnpId(id: string): boolean {
  return id.split(':')[1] === 'ins' && !snpIdInserted(id);
}

// ---------------------------------------------------------------------------- this session's scans

export interface VariantsStore {
  /** Full scans by scan key (the panel keeps a trimmed copy). */
  scans: Record<string, SnpScan>;
  /**
   * The latest scan per dataset (the SNP channel draws it). A scan of a panel's subset of the reads (a split panel's,
   * a filtered one's) is that panel's, under "<dataset>|<panel state key>": it does not hide the dataset's scan in the
   * other panels (a split panel's scan has no SNP at the SNP it was split by).
   */
  latest: Record<string, string>;
  /** Per-panel metadata (`target`, `clientKey`) kept independent from the shared server `scan_key`
   *  object so simultaneously active panels sharing identical SNP data never overwrite each other's
   *  target/clientKey (Round 41 L1). */
  panelMeta: Record<string, { target?: SnpScan['target']; clientKey?: string }>;
  /** A scan running for a dataset (its view), for the channel's and panel's status. */
  scanning: Record<string, boolean>;
  hovered: string | null;
  putScan: (scan: SnpScan, originPanelKey?: string) => void;
  setScanning: (datasetId: string, on: boolean) => void;
  setHovered: (id: string | null) => void;
}

const MAX_SCANS = 8;

const hasPanelScope = (target: SnpScan['target'] | undefined): boolean =>
  Boolean(target && (target.readIds !== undefined || Boolean(target.filterGroups?.length)));

export const useVariantsStore = create<VariantsStore>(set => ({
  scans: {},
  latest: {},
  panelMeta: {},
  scanning: {},
  hovered: null,
  putScan: (scan, originPanelKey) => {
    set(s => {
      const scans = { ...s.scans, [scan.scan_key]: scan };
      const keys = Object.keys(scans);
      if (keys.length > MAX_SCANS) for (const k of keys.slice(0, keys.length - MAX_SCANS)) delete scans[k];
      const latest = { ...s.latest };
      const panelMeta = { ...s.panelMeta };
      if (hasPanelScope(scan.target)) {
        const lk = latestKey(scan.dataset_id, scan.target?.panelKey ?? originPanelKey);
        latest[lk] = scan.scan_key;
        panelMeta[lk] = {
          ...(scan.target !== undefined ? { target: scan.target } : {}),
          ...(scan.clientKey !== undefined ? { clientKey: scan.clientKey } : {}),
        };
      } else {
        latest[scan.dataset_id] = scan.scan_key;
        panelMeta[scan.dataset_id] = {
          ...(scan.target !== undefined ? { target: scan.target } : {}),
          ...(scan.clientKey !== undefined ? { clientKey: scan.clientKey } : {}),
        };
        // Clear that panel's stale restricted entry once it scans unrestricted, while leaving
        // other panels' independent subset/split scans intact (Round 39 M7).
        const clearedKey = originPanelKey ?? scan.target?.panelKey ?? scan.dataset_id;
        const clearedLk = latestKey(scan.dataset_id, clearedKey);
        delete latest[clearedLk];
        delete panelMeta[clearedLk];
      }
      return { scans, latest, panelMeta };
    });
    // A saved 3.2.0 SNP id of an insertion (no bases) names this scan's call of its dataset: the call's id from now on.
    const v = variantsPanelState();
    // (a tick that names its datasets, G5 #12, is migrated by its one dataset's scan only, never by the panel's dataset;
    // one ticked in several datasets stays as it is: each dataset's own call, read by length)
    const ins = (v as { selectedIn?: Record<string, string[]> } | undefined)?.selectedIn ?? {};
    const ofScan = (id: string) => (ins[id]?.length ? ins[id].length === 1 && ins[id][0] === scan.dataset_id
      : !v?.datasetId || v.datasetId === scan.dataset_id);
    if (v?.selected?.length && v.selected.some(ofScan)) {
      // (only ticks on this scan's chromosome: a tick of another chromosome is another call, G4 #11)
      const here = (id: string) => { const on = v.selectedOn?.[id]; return ofScan(id) && (!on?.length || on.some(c => sameChrom(c, scan.region.chrom))); };
      const migrated = migrateSnpIds(v.selected.filter(here), scan.snps ?? []);
      const next = migrated ? [...v.selected.filter(id => !here(id)), ...migrated] : null;
      // (a renamed tick keeps its chromosomes)
      if (next) {
        const chromsOf = (id: string) => v.selectedOn?.[id] ?? v.selected!.filter(old => snpIdNames(old, id)).flatMap(old => v.selectedOn?.[old] ?? []);
        updateVariantsState({ selected: next, selectedOn: Object.fromEntries(next.map((id): [string, string[]] => [id, [...new Set(chromsOf(id))]])
          .filter(([, c]) => c.length)), selectedIn: Object.fromEntries(Object.entries(ins).filter(([k]) => next.includes(k))) } as never);
      }
    }
  },
  setScanning: (datasetId, on) => set(s => ({ scanning: { ...s.scanning, [datasetId]: on } })),
  setHovered: id => set(s => (s.hovered === id ? s : { hovered: id })),
}));

/** The `latest` key of a dataset's scan, or of a panel's scan of some of its reads. */
export function latestKey(datasetId: string, panelKey?: string): string {
  return panelKey ? `${datasetId}|${panelKey}` : datasetId;
}

/**
 * The scan the channel and the tabs show for a dataset: this session's latest, else the one the panel kept. A
 * channel passes its panel's state key: that panel's own subset scan first, and another panel's subset scan never.
 */
export function scanFor(datasetId: string | null | undefined, store: Pick<VariantsStore, 'scans' | 'latest'> & { panelMeta?: VariantsStore['panelMeta'] },
  panel: VariantsPanelState | undefined, panelKey?: string): SnpScan | null {
  if (!datasetId) return null;
  const ownLk = panelKey ? latestKey(datasetId, panelKey) : undefined;
  const own = ownLk ? store.latest[ownLk] : undefined;
  if (own && store.scans[own]) {
    const meta = ownLk ? store.panelMeta?.[ownLk] : undefined;
    return meta ? { ...store.scans[own], ...meta } : store.scans[own];
  }
  const key = store.latest[datasetId];
  if (key && store.scans[key]) {
    const meta = store.panelMeta?.[datasetId];
    return meta ? { ...store.scans[key], ...meta } : store.scans[key];
  }
  const kept = panel?.scan && panel.scan.dataset_id === datasetId ? panel.scan : null;
  if (kept && panelKey !== undefined && hasPanelScope(kept.target) && kept.target?.panelKey !== panelKey) return null;
  return kept;
}

/** The SNPs a table or channel shows: passing ones (both strands, DAF-safe) unless all are asked for. */
export function shownSnps(scan: SnpScan | null, passingOnly: boolean): Snp[] {
  if (!scan) return [];
  return passingOnly ? scan.snps.filter(s => s.passes) : scan.snps;
}

/** A SNP's place, 1-based: an insertion is between its anchor and the next base, as Find shows it (100^101; Codex
 *  audit 63 M1 #18, G5 #23). */
export function snpPosition(snp: Pick<Snp, 'pos' | 'kind'>): string {
  return snp.kind === 'ins' ? `${(snp.pos + 1).toLocaleString()}^${(snp.pos + 2).toLocaleString()}` : (snp.pos + 1).toLocaleString();
}

/** "chr2L:9,463,438 A>G" (1-based, as the browser shows positions). */
export function snpLabel(snp: Pick<Snp, 'pos' | 'kind' | 'ref' | 'alleles' | 'alt' | 'length'> & { inserted?: string | null }, chrom?: string): string {
  const where = `${chrom ? `${chrom}:` : ''}${snpPosition(snp)}`;
  return `${where} ${snpChange(snp)}`;
}

export function snpChange(snp: Pick<Snp, 'kind' | 'ref' | 'alleles' | 'alt' | 'length'> & { inserted?: string | null }): string {
  // (An insertion's bases when known: +T and +G at one anchor are two alleles, Codex r3.)
  if (snp.kind === 'ins') return `ins ${snp.length} bp${snp.inserted ? ` +${snp.inserted}` : ''}`;
  if (snp.kind === 'del') return `del ${snp.length} bp`;
  if (snp.ref && snp.alleles.includes(snp.ref)) return `${snp.ref}>${snp.alt}`;
  if (snp.ref) return `${snp.ref}>${snp.alleles[0]}/${snp.alleles[1]}`;
  return `${snp.alleles[0]}/${snp.alleles[1]}`;
}
