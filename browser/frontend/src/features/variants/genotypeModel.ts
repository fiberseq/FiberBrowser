/**
 * Variants › Genotype (3.2.1 V5): the model behind the one genotype action and the Genotype tab.
 *
 * - `variants.genotype` holds the tab's options (contract §1: V5's shape). 3.2.0's `combo` options are read into it,
 *   and `combo` is still written beside it for 3.2.0 readers.
 * - The input is the selected variants, in selection order: the one selection's variant refs (`selectedFeatures`:
 *   SVs, SNP hits, lift differences, graph bubbles) and the SNPs ticked in the SNP channel (`variants.selected`).
 * - The engine is `POST /api/variants/genotype` (services/variant_genotype.py): per pooled dataset, groups of reads by
 *   genotype; its response lines the groups up across datasets in one table.
 */
import { strandsByDataset } from './scanTarget';
import { fetchJson } from '../../api/sharedFetch';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { signalFilterUrl } from '../../utils/signalFilters';
import { variantScanIdentity } from './scanTarget';
import type { FeatureRef } from '../../stores/featureStore';
import { usePanelGenomeStore } from '../../stores/panelGenomeStore';
import { hiddenReadsByDataset } from '../../utils/hiddenReads';
import type { SplitGrouping } from '../../utils/splitPanels';
import type { AlleleGroup, AlleleGrouping, Snp, SnpParams } from './api';
import { svClusterOfFeature, svOfFeature, svShortName } from './svFeatures';
import { variantSplitGrouping } from './variantSplit';
import { canonicalChrom, parseSnpId } from './variantIdentity';
import {
  DEFAULT_COMBO_OPTIONS, effectiveEvidencePolicy, snpLabel, type ComboOptions, type EvidencePolicy, type VariantRef, type VariantsPanelState,
} from './variantsState';

// ---------------------------------------------------------------- options (variants.genotype)
export type GenotypeSource = 'selected' | 'informative' | 'hp' | 'haplotype';
export const GENOTYPE_SOURCES: GenotypeSource[] = ['selected', 'informative', 'hp', 'haplotype'];

export interface GenotypeOptions {
  source: GenotypeSource;
  /** Require calls at all selected variants (off: partial genotypes, "?" where a read has no call). */
  requireAll: boolean;
  /** Groups under this share of the grouped reads (and under 3 reads) merge into Other. */
  minFraction: number;
  /** Label two complementary SNP combinations holding most reads H1 / H2 (local labels, not phasing). */
  labelH1H2: boolean;
}

export const DEFAULT_GENOTYPE_OPTIONS: GenotypeOptions = {
  source: 'selected', requireAll: !DEFAULT_COMBO_OPTIONS.partial, minFraction: DEFAULT_COMBO_OPTIONS.minFraction,
  labelH1H2: DEFAULT_COMBO_OPTIONS.autoPhase,
};

const clamp = (x: unknown, d: number, lo: number, hi: number) => (typeof x === 'number' && Number.isFinite(x) ? Math.min(hi, Math.max(lo, x)) : d);

/** The tab's options from a saved state: `genotype`, else 3.2.0's `combo` read into it, else the defaults. */
export function genotypeOptions(s: Pick<VariantsPanelState, 'genotype' | 'combo'> | undefined): GenotypeOptions {
  const g = (s?.genotype && typeof s.genotype === 'object' ? s.genotype : null) as Record<string, unknown> | null;
  const c = (s?.combo && typeof s.combo === 'object' ? s.combo : null) as Partial<ComboOptions> | null;
  const D = DEFAULT_GENOTYPE_OPTIONS;
  if (g) {
    return {
      source: GENOTYPE_SOURCES.includes(g.source as GenotypeSource) ? g.source as GenotypeSource : D.source,
      requireAll: typeof g.requireAll === 'boolean' ? g.requireAll : D.requireAll,
      minFraction: clamp(g.minFraction, D.minFraction, 0, 0.5),
      labelH1H2: typeof g.labelH1H2 === 'boolean' ? g.labelH1H2 : D.labelH1H2,
    };
  }
  if (c) {
    return {
      source: c.source === 'informative' || c.source === 'hp' ? c.source : 'selected',
      requireAll: typeof c.partial === 'boolean' ? !c.partial : D.requireAll,
      minFraction: clamp(c.minFraction, D.minFraction, 0, 0.5),
      labelH1H2: typeof c.autoPhase === 'boolean' ? c.autoPhase : D.labelH1H2,
    };
  }
  return { ...D };
}

/** The state patch for new options: `genotype`, and 3.2.0's `combo` beside it (a 3.2.0 reader's Combinations). */
export function genotypePatch(o: GenotypeOptions): Pick<VariantsPanelState, 'genotype' | 'combo'> {
  return {
    genotype: { ...o },
    combo: { source: o.source === 'informative' || o.source === 'hp' ? o.source : 'selected', partial: !o.requireAll,
      minFraction: o.minFraction, autoPhase: o.labelH1H2 },
  };
}

// ---------------------------------------------------------------- the input: selected variants
export const GENOTYPE_REF_KINDS = ['sv', 'var-snp', 'var-diff', 'graph-bubble'];
/** SVs, differences and graph variants one grouping takes (the SV combo's limit); SNPs: the alleles route's own. */
export const MAX_SV_LIKE = 4;

export interface GenotypeInput {
  /** A stable key (the chip's), its kind and name. */
  key: string;
  kind: 'snp' | 'sv' | 'difference' | 'graph';
  label: string;
  /** The ref in the one selection (absent for a SNP ticked only in the SNP channel). */
  ref?: VariantRef;
  /** A SNP's id ("<pos0>:<kind>:<a1>/<a2>"). */
  snpId?: string;
  datasetId?: string;
  chrom?: string;
  start?: number;
  end?: number;
}

/** The SNP id a var-snp ref stands for ("snp:<dataset>:<chrom>:<id>"). */
export function snpIdOfRef(f: FeatureRef): string | null {
  if ((f.kind as string) !== 'var-snp') return null;
  const m = /^snp:[^:]*:[^:]*:(.+)$/.exec(f.id);
  return m ? m[1] : null;
}

/** The chromosome a var-snp ref is on: its own, else its id's ("snp:<dataset>:<chrom>:<id>"). */
export function snpChromOfRef(f: FeatureRef): string | null {
  return f.chrom ?? /^snp:[^:]*:([^:]+):/.exec(f.id)?.[1] ?? null;
}

/** Whether a selected ref is this SNP input's: the same id on the same chromosome (Codex audit 63 G3 #16: removing
 *  one chip never drops the same local id ticked on another chromosome). */
export function refIsSnpInput(f: FeatureRef, snpId: string, chrom: string | null | undefined): boolean {
  if (snpIdOfRef(f) !== snpId) return false;
  const on = snpChromOfRef(f);
  return !chrom || !on || canonicalChrom(on) === canonicalChrom(chrom);
}

const snpPos = (id: string) => Number(id.split(':')[0]);

/**
 * The selected variants, in selection order: the one selection's variant refs, then SNPs ticked only in the SNP
 * channel (or the classic SNPs tab). A SNP selected both ways is one input.
 */
export function genotypeInputs(selected: readonly FeatureRef[], snpIds: readonly string[], describe: (id: string) => string,
  snpChrom?: string | null, tickChroms?: Readonly<Record<string, readonly string[]>>): GenotypeInput[] {
  const out: GenotypeInput[] = [];
  const seenSnps = new Set<string>();
  // One SNP id on one chromosome is one column (Codex audit 63 D-6: the same id on another chromosome is another call).
  const snpKey = (chrom: string | null | undefined, id: string) => `${chrom ? canonicalChrom(chrom) : ''}|${id}`;
  for (const f of selected) {
    if (!GENOTYPE_REF_KINDS.includes(f.kind)) continue;
    const ref = f as VariantRef;
    if ((f.kind as string) === 'var-snp') {
      const id = snpIdOfRef(f);
      // (a forwarded ref may carry its chromosome in its id only: snp:<dataset>:<chrom>:<id>, G4 #11)
      const fc = snpChromOfRef(f) ?? undefined;
      // One SNP id is one column (ticked in two datasets: one call position, alleles and bases).
      if (id && seenSnps.has(snpKey(fc, id))) continue;
      if (id) seenSnps.add(snpKey(fc, id));
      out.push({ key: `snp:${fc ? `${canonicalChrom(fc)}:` : ''}${id ?? f.id}`, kind: 'snp', label: id ? describe(id) : f.label ?? f.id, ref,
        snpId: id ?? undefined, chrom: fc, start: f.start, end: f.end, datasetId: f.hubHit?.datasets?.[0] ?? (/^snp:([^:]+):/.exec(f.id)?.[1] || undefined) });
    } else if (f.kind === 'sv') {
      const sv = svOfFeature(f);
      out.push({ key: `sv:${f.datasetId}:${f.id}`, kind: 'sv', label: f.label || (sv ? svShortName(sv) : f.id), ref,
        datasetId: f.datasetId, chrom: f.chrom, start: f.start, end: f.end });
    } else {
      out.push({ key: `${f.kind}:${f.id}`, kind: (f.kind as string) === 'var-diff' ? 'difference' : 'graph', label: f.label || f.id, ref,
        chrom: f.chrom, start: f.start, end: f.end });
    }
  }
  for (const id of snpIds) {
    // A tick made on a chromosome is that chromosome's call (Codex audit 63 m1 #5), one input per chromosome it was
    // ticked on; a tick without one (a 3.2.0 session) is the shown scan's, `snpChrom`, when known.
    const on = tickChroms?.[id]?.length ? tickChroms[id] : null;
    for (const chrom of on ?? [snpChrom ?? null]) {
      if (seenSnps.has(snpKey(chrom, id)) || (!chrom && [...seenSnps].some(k => k.endsWith(`|${id}`)))) continue;
      seenSnps.add(snpKey(chrom, id));
      // (A shown-scan tick's key stays the id: the scan's chromosome arriving is not another input.)
      out.push({ key: on ? `snp:${canonicalChrom(chrom!)}:${id}` : `snp:${id}`, kind: 'snp', label: describe(id), snpId: id,
        ...(chrom ? { chrom } : {}), start: snpPos(id), end: snpPos(id) + 1 });
    }
  }
  return out;
}

export const svLike = (inputs: readonly GenotypeInput[]) => inputs.filter(i => i.kind !== 'snp');

/** Why selected SNPs can't be read in this view (Codex audit 63 D-6): a SNP of another chromosome is read where it is
 *  (the engine reads the view's chromosome), never at the same position here. Null: none is elsewhere. */
export function snpChromProblem(inputs: readonly GenotypeInput[], viewChrom: string): string | null {
  const off = inputs.filter(i => i.kind === 'snp' && i.chrom && canonicalChrom(i.chrom) !== canonicalChrom(viewChrom));
  if (!off.length) return null;
  return `The selected SNP${off.length > 1 ? 's are' : ' is'} on ${[...new Set(off.map(i => i.chrom))].join(', ')}, not on this view's ${viewChrom}: go there to group by ${off.length > 1 ? 'them' : 'it'}, or untick ${off.length > 1 ? 'them' : 'it'}.`;
}

/** Why these inputs can't be grouped together, or null. */
export function inputProblem(inputs: readonly GenotypeInput[]): string | null {
  if (!inputs.length) return 'Select variants in Find (tick rows), the SV row (shift-click) or the SNP channel.';
  const n = svLike(inputs).length;
  if (n > MAX_SV_LIKE) return `${n} SVs, differences and graph variants are selected: a genotype group takes ${MAX_SV_LIKE} or fewer. Untick some in Find.`;
  const chroms = new Set(inputs.map(i => i.chrom).filter(Boolean));
  if (chroms.size > 1) return 'The selected variants are on different chromosomes: select variants of one locus.';
  return null;
}

/** An engine ref as the request means it (Genotype's cache key): no label or chromosome text, a SNP's alleles as a set;
 *  what the scan adds (an insertion's bases) is part of it (Codex audit 63 G4 #14). */
export function genotypeRefIdentity(ref: Record<string, unknown>): Record<string, unknown> {
  const snp = ref.snp as { alleles?: string[] } | undefined;
  return { ...ref, label: undefined, chrom: undefined, ...(snp?.alleles ? { snp: { ...snp, alleles: [...snp.alleles].sort() } } : {}) };
}

/** The engine's ref for one input. */
/**
 * The datasets a genotype source groups, and why the others are left out (Codex audit 63 G5 #17: Genotype and
 * Compare share it): selected variants, every dataset; haplotypes, the lifted ones; HP tags and informative SNPs, the
 * aligned (native) ones, and for HP only those whose scan holds HP-tagged reads (`hpTagged`: a dataset's tagged reads,
 * undefined when it has no scan yet).
 */
export function genotypeSourcePool(source: string, ids: readonly string[], kindOf: (id: string) => string,
  hpTagged: (id: string) => number | undefined = () => undefined): { pool: string[]; why: string | null } {
  if (source === 'haplotype') {
    const pool = ids.filter(id => kindOf(id) === 'lifted');
    return { pool, why: pool.length ? null : 'Haplotype groups come from a lifted dataset: none is compared here.' };
  }
  if (source === 'hp' || source === 'informative') {
    const native = ids.filter(id => kindOf(id) === 'native');
    if (!native.length) return { pool: [], why: 'HP tags and informative SNPs are read from an aligned BAM: none is compared here.' };
    if (source === 'informative') return { pool: native, why: null };
    const tagged = native.filter(id => (hpTagged(id) ?? 0) > 0);
    return { pool: tagged, why: tagged.length ? null : 'No compared dataset has HP-tagged reads (scan it to see its HP tags): HP groups need them.' };
  }
  return { pool: [...ids], why: null };
}

/** The Find hit a SNP or SV ref carries, whichever field holds it (a ticked pooled row's pooledHit, a handed-off or
 *  saved one's hubHit): the engine reads each dataset by its rules, and refuses a saved row below the SV floor (Codex
 *  audit 63 G5 #10). Another set's hub hit is not sent with an SV or SNP. */
export function findHitOf(ref: unknown): Record<string, unknown> | undefined {
  const r = ref as { pooledHit?: unknown; hubHit?: unknown } | undefined;
  for (const h of [r?.pooledHit, r?.hubHit]) {
    const hit = h as { setId?: string; stateSpec?: unknown } | undefined;
    if (hit && typeof hit === 'object' && hit.setId === 'browser:variants-find' && hit.stateSpec && typeof hit.stateSpec === 'object')
      return hit as Record<string, unknown>;
  }
  const pooled = r?.pooledHit;
  return pooled && typeof pooled === 'object' ? pooled as Record<string, unknown> : undefined;
}

export function engineRef(input: GenotypeInput, scanSnps: readonly Snp[] = []): Record<string, unknown> {
  if (input.kind === 'snp') {
    const id = input.snpId!;
    const call = scanSnps.find(s => s.id === id);
    // One decoder (Codex audit 63 D-10): an indel's event allele, length and bases come from the id, whichever side of
    // it the event is on (an insertion-major id is `+1/ref`); the server checks what is sent against the id.
    const p = parseSnpId(id);
    // (its chromosome goes with it: the engine refuses one of another chromosome than its request, Codex audit 63 m1 #4)
    const on = input.chrom ? { chrom: input.chrom } : {};
    const pooled = findHitOf(input.ref);
    const hit = pooled ? { hit: pooled } : {};
    if (!p) return { kind: 'snp', id, label: input.label, ...on, snp: { id }, ...hit };
    const inserted = p.inserted ?? (p.kind === 'ins' ? call?.inserted ?? null : null);
    const alt = p.kind === 'snv' ? (call?.alt && p.alleles.includes(call.alt) ? call.alt : p.alleles[1]) : p.alt;
    return { kind: 'snp', id, label: input.label, ...on, snp: { id, pos: p.pos, kind: p.kind, alleles: call?.alleles ?? p.alleles, alt,
      length: p.length, ...(inserted ? { inserted } : {}) }, ...hit };
  }
  if (input.kind === 'sv') {
    const f = input.ref!;
    // (a pooled Find row's per-dataset rules: the engine reads each dataset by its own, G3 #3)
    const pooled = findHitOf(f);
    return { kind: 'sv', id: f.id, label: input.label, dataset_id: f.datasetId, ...(f.chrom ? { chrom: f.chrom } : {}), sv: svEngineShape(f),
      ...(pooled ? { hit: pooled } : {}) };
  }
  const f = input.ref!;
  return { kind: input.kind, id: f.id, label: input.label, ...(f.hubHit ? { hit: f.hubHit } : {}) };
}

/**
 * An SV ref as the engine takes it: `t:ref:len`, and its target end where it has one (Codex r2 HIGH 3): a
 * replacement's (`svShape`, any t; compareModel.ts sends the same) or a deletion's span.
 */
export function svEngineShape(f: FeatureRef & { svShape?: unknown }): { t: 'D' | 'I'; ref: number; len: number; end?: number } {
  const c = svClusterOfFeature(f)!;
  const shaped = c.ref_len != null && c.alt_len != null;
  return { t: c.t, ref: c.ref, len: c.len, ...(shaped || (c.t === 'D' && c.end > c.ref + 1) ? { end: c.end } : {}) };
}

/**
 * The read settings a Genotype table is computed under, beside its request (Codex r2 HIGH 4; the confirmed quality /
 * read-setting revisions are read by the tab from their stores): the refresh generation (a dataset's settings
 * confirmed, a session restored), the signal filters and the uncalled-read setting (what the request's URL carries),
 * and each pooled dataset's source (another file under a reused id).
 */
export function genotypeSettingsKey(s: Pick<BrowserState, 'refreshGeneration' | 'datasets' | 'minFootprints' | 'signalFilters' | 'fastaPath'>,
  pool: readonly string[]): string {
  return JSON.stringify([s.refreshGeneration ?? 0, signalFilterUrl('/api/variants/genotype'), s.minFootprints === -1,
    pool.map(d => variantScanIdentity(s as BrowserState, d))]);
}

/** The policy the engine reads: Find's effective policy (variantsState.ts effectiveEvidencePolicy): the shared tiers,
 *  duplicates / QC-fail from the read track's Show duplicates / QC-fail alone (the reads drawn). Also the hub states'. */
export function effectivePolicy(policy: EvidencePolicy): EvidencePolicy {
  return effectiveEvidencePolicy(policy, useBrowserStore.getState());
}

// ---------------------------------------------------------------- the engine
export interface GenotypeDatasetResult extends Partial<Omit<AlleleGrouping, 'dataset_id' | 'groups'>> {
  dataset_id: string;
  engine: 'alleles' | 'states' | 'haplotype' | null;
  groups: AlleleGroup[];
  assignments?: Record<string, number>;
  notes: string[];
}

export interface GenotypeTableRow {
  key: string; label: string; kind: AlleleGroup['kind']; alleles: string[];
  counts: Record<string, number>; shares: Record<string, number | null>;
}

export interface GenotypeResult {
  source: GenotypeSource;
  policy: EvidencePolicy;
  columns: { id: string; name: string; kind: 'snv' | 'sv' }[];
  datasets: GenotypeDatasetResult[];
  table: GenotypeTableRow[];
  notes: string[];
  region: { chrom: string; start: number; end: number };
}

export interface GenotypeRequest {
  chrom: string; start: number; end: number;
  datasets: string[];
  refs: Record<string, unknown>[];
  source: GenotypeSource;
  options: GenotypeOptions;
  policy: EvidencePolicy;
  params?: SnpParams;
  readIds?: Record<string, string[]>;
  genome?: string;
}

export function genotypeBody(r: GenotypeRequest): Record<string, unknown> {
  return {
    chrom: r.chrom, start: Math.floor(r.start), end: Math.ceil(r.end), datasets: r.datasets, refs: r.source === 'selected' ? r.refs : [],
    source: r.source, partial: !r.options.requireAll, min_fraction: r.options.minFraction, auto_phase: r.options.labelH1H2,
    policy: r.policy, ...(r.params ? { params: r.params } : {}), ...(r.readIds ? { read_ids: r.readIds } : {}),
    conflict_options: useBrowserStore.getState().svConflictOptions,
    ...hiddenOf(r.datasets),
    // Each dataset's DAF strand when its panel shows one: its groups are that strand's reads (3.1.4 merge Codex #5).
    ...(() => { const st = strandsByDataset(useBrowserStore.getState(), r.datasets); return Object.keys(st).length ? { strands: st } : {}; })(),
  };
}

/** The reads hidden with Hide read in these datasets: never grouped, so a hidden read never decides whether a group
 *  reaches Min reads (Codex audit 63 G4 #3; Compare sends the same at its top level). */
function hiddenOf(datasets: readonly string[]): { hidden_reads?: Record<string, string[]> } {
  const all = hiddenReadsByDataset(useBrowserStore.getState());
  const out = Object.fromEntries(datasets.filter(d => all[d]?.length).map(d => [d, all[d]]));
  return Object.keys(out).length ? { hidden_reads: out } : {};
}

export function fetchGenotype(r: GenotypeRequest, signal?: AbortSignal): Promise<GenotypeResult> {
  const genome = r.genome ?? (r.datasets.length === 1 ? usePanelGenomeStore.getState().assignments[r.datasets[0]] : undefined);
  const url = genome ? `/api/variants/genotype?panel_genome=${encodeURIComponent(genome)}` : '/api/variants/genotype';
  return fetchJson<GenotypeResult>(url, { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(genotypeBody(r)), signal });
}

/** One dataset's groups as an allele grouping (the appliers' input: group in a panel, split into panels). */
export function asAlleleGrouping(res: GenotypeResult, d: GenotypeDatasetResult): AlleleGrouping {
  return {
    groups: d.groups, assignments: d.assignments ?? {}, n_reads: d.n_reads ?? 0, covering: d.covering ?? 0,
    placed: d.placed, partial: d.partial, threshold: d.threshold ?? 0, distinct: d.distinct ?? 0, snps: d.snps ?? [],
    phase: d.phase ?? null, tags: d.tags ?? null, scan_key: d.scan_key ?? `genotype:${d.dataset_id}`, dataset_id: d.dataset_id,
    region: d.region ?? res.region, mode: d.mode ?? 'genotype', ...(d.svs ? { svs: d.svs } : {}),
    columns: d.columns ?? res.columns, ...(d.sv_evidence_levels ? { sv_evidence_levels: d.sv_evidence_levels } : {}),
  };
}

/** A group's identity across datasets (services/variant_genotype.py group_key): the join key the engine stamps on it
 *  (its alleles at its columns, in the one column order: Codex r2 HIGH 2), else its alleles (a 3.2.0 grouping). */
export function groupKey(g: Pick<AlleleGroup, 'kind' | 'alleles' | 'key' | 'label'> & { join_key?: string }): string {
  if (g.join_key) return g.join_key;
  if (g.kind === 'combo') return (g.alleles ?? []).map(String).join('|') || String(g.key ?? g.label);
  return String(g.kind);
}

/**
 * The pooled split: one SplitGrouping over every dataset with reads, its groups lined up by genotype (each keeps its
 * datasets' read names), so the dialog opens ticked groups × datasets (a group without reads in a dataset opens no
 * panel there). Each dataset's rule extras (SV evidence levels, carried insertions, SNP alleles) are kept.
 */
export function pooledSplitGrouping(res: GenotypeResult, title: string, snps: readonly Snp[] = []): SplitGrouping {
  const parts = res.datasets.filter(d => d.engine && d.groups.some(g => g.count > 0))
    .map(d => ({ d, split: variantSplitGrouping(asAlleleGrouping(res, d), d.dataset_id, title, snps) }));
  if (parts.length === 1) {
    // One dataset: 3.2.0's split, its groups keyed by genotype (the Genotype table's ticks name them so).
    const { d, split } = parts[0];
    return { ...split, groups: split.groups.map(g => { const src = d.groups.find(x => String(x.id) === g.key); return src ? { ...g, key: groupKey(src) } : g; }) };
  }
  const merged = new Map<string, SplitGrouping['groups'][number]>();
  // Each dataset's split columns and each group's extras stay that dataset's (Codex audit 63 D-15): a panel of B
  // never carries A's insertions, evidence levels or alleles, nor a column list of another length than its alleles.
  const rule: SplitGrouping['rule'] = { kind: 'frozen' };
  const ruleBy: NonNullable<SplitGrouping['ruleBy']> = {};
  for (const { d, split } of parts) {
    const own = { ...(split.rule.splitSvs ? { splitSvs: split.rule.splitSvs } : {}), ...(split.rule.splitSnps ? { splitSnps: split.rule.splitSnps } : {}) };
    if (Object.keys(own).length) ruleBy[d.dataset_id] = own;
    for (const g of split.groups) {
      const source = d.groups.find(x => String(x.id) === g.key);
      const key = source ? groupKey(source) : g.key;
      const extras = g.ruleExtras ? { [d.dataset_id]: g.ruleExtras } : {};
      const have = merged.get(key);
      if (have) {
        have.ids = { ...have.ids, ...g.ids };
        have.count += g.count;
        have.ruleExtrasBy = { ...have.ruleExtrasBy, ...extras };
      } else {
        const { ruleExtras: _first, ...rest } = g;
        merged.set(key, { ...rest, key, label: source && g.label.includes(' (') ? source.label.split(' (')[0] : g.label, ids: { ...g.ids },
          ruleExtrasBy: extras });
      }
    }
  }
  return { title, rule, ...(Object.keys(ruleBy).length ? { ruleBy } : {}), labelsComplete: parts.some(p => p.split.labelsComplete) || undefined,
    locus: { ...res.region, label: title }, groups: [...merged.values()] };
}

/** "INS 400 bp + 12,501 C>A" for titles. */
export function inputsTitle(inputs: readonly GenotypeInput[]): string {
  if (inputs.length > 4) return `${inputs.length} variants`;
  return inputs.map(i => i.label).join(' + ');
}

/** A SNP's chip label from a scan's calls ("C>A @ 12,501"), or its position. */
export function describeSnp(id: string, snps: readonly Snp[], chrom?: string): string {
  const s = snps.find(x => x.id === id);
  if (s) return snpLabel(s, chrom);
  // (the one decoder, audit 63 Codex m1 #16: an indel's length and bases, a SNV's pair)
  const p = parseSnpId(id);
  if (!p) return id;
  const change = p.kind === 'snv' ? p.alleles.join('>') : `${p.kind} ${p.length} bp${p.inserted ? ` +${p.inserted}` : ''}`;
  // (an insertion is between its anchor and the next base, as Find shows it: 100^101, M1 #18)
  return p.kind === 'ins' ? `${change} @ ${(p.pos + 1).toLocaleString()}^${(p.pos + 2).toLocaleString()}` : `${change} @ ${(p.pos + 1).toLocaleString()}`;
}

/** The test id family of Genotype's Group / Split buttons: 3.2.0's for the same input (SNPs only: the SNPs tab's;
 *  SVs only: the SV combo bar's; anything else: Combinations'). */
export function actionTestIds(inputs: readonly GenotypeInput[], source: GenotypeSource): { group: string; split: string } {
  if (source === 'selected' && inputs.length && inputs.every(i => i.kind === 'snp')) return { group: 'variants-group', split: 'variants-split' };
  if (source === 'selected' && inputs.length && inputs.every(i => i.kind === 'sv')) return { group: 'variants-sv-combo-group', split: 'variants-sv-combo-split' };
  return { group: 'variants-combos-group', split: 'variants-combos-split' };
}
