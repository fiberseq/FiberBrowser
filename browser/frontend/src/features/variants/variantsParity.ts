/**
 * The notebook link for the Variants panel (3.2.1 V7b, API parity): `applyVariantsUpdate` applies a notebook's
 * `variants` operation (BrowserClient.set_variants_tab, group_by_genotype, split_by_genotype); `variantsSnapshot`
 * reports the panel's state back (BrowserClient.get_variants_state, settings `variants_state`).
 *
 * Genotype operations carry the engine's reply the notebook computed (`POST /api/variants/genotype`, the same
 * request the panel sends), so what Python returns is what the browser applies: Group runs the one genotype action
 * with that result; Split opens the pooled split's panels for the groups the notebook named (the dialog's limits are
 * checked in Python, and openSplitPanels refuses more than the hard limit).
 */
import { useBrowserStore } from '../../stores/browserStore';
import { signalFilterParams } from '../../utils/signalFilters';
import { syncJupyterBrowserSettings } from '../../api/jupyter';
import { openSplitPanels, splitSourcePanels } from '../../utils/splitPanels';
import { genotypeReadScope, openReadDatasets, runGenotypeAction, useGenotypeStore, variantGenome } from './genotypeActions';
import { poolDatasets } from './findModel';
import { datasetPanelView } from '../../utils/panelScope';
import { genotypeOptions, pooledSplitGrouping, type GenotypeResult } from './genotypeModel';
import { openVariantsAt } from './variantsOpeners';
import { SPLIT_HARD_LIMIT, variantSplitRows } from './variantSplit';
import { variantsClassic } from './variantsClassicFlag';
import { displayedReadIds, strandsByDataset, svScanTarget, variantScanTarget } from './scanTarget';
import { chooseDataset, variantDatasets } from './useSnpScan';
import {
  FIND_KINDS, INSPECT_VIEWS, VARIANTS_PANEL, VARIANTS_TABS, normalizeVariantsState, updateVariantsPolicy, updateVariantsState,
  variantsPanelState, type EvidencePolicy, type FindKind, type InspectView, type VariantRef, type VariantsTab,
} from './variantsState';

type Rec = Record<string, unknown>;
const isRec = (v: unknown): v is Rec => Boolean(v) && typeof v === 'object' && !Array.isArray(v);

/** What this tab did with the notebook's genotype operations (audit 63 D-24): `{op_id, action, ok, message,
 *  panel_ids, group_keys}`, the last 20, reported in variants_state.ops so group_by_genotype / split_by_genotype
 *  return what the tab actually did (the panels it opened, or why it refused), not what was asked. */
const acks: Rec[] = [];
export function variantsOpAcks(): Rec[] { return acks.map(a => ({ ...a })); }
export function resetVariantsOpAcks(): void { acks.length = 0; }

function acknowledge(raw: Rec, ok: boolean, message: string | null, extra: Rec = {}): void {
  if (typeof raw.op_id !== 'string' || !raw.op_id) return;
  acks.push({ op_id: raw.op_id, action: raw.action ?? null, ok, message, ...extra });
  while (acks.length > 20) acks.shift();
  // Report it now: a refusal changes no panel, so the debounced settings sync would not carry it.
  void syncJupyterBrowserSettings({ variants_state: variantsSnapshot() } as never).catch(() => {});
}

/** Apply one notebook `variants` operation. Returns why it did nothing, or null. */
export async function applyVariantsUpdate(raw: unknown): Promise<string | null> {
  if (!isRec(raw)) return null;
  const why = await applyVariantsOp(raw);
  return why;
}

async function applyVariantsOp(raw: Rec): Promise<string | null> {
  if (raw.op === 'place') {
    const tab = VARIANTS_TABS.includes(raw.tab as VariantsTab) ? raw.tab as VariantsTab : 'find';
    const view = INSPECT_VIEWS.includes(raw.view as InspectView) ? raw.view as InspectView : undefined;
    const focus = isRec(raw.focus) && typeof raw.focus.kind === 'string' ? raw.focus as unknown as VariantRef : undefined;
    openVariantsAt({ tab, ...(view ? { view } : {}) }, focus);
    if (FIND_KINDS.includes(raw.find_kind as FindKind)) updateVariantsState({ findKind: raw.find_kind as FindKind });
    if (isRec(raw.policy)) updateVariantsPolicy(raw.policy as Partial<EvidencePolicy>);
    return null;
  }
  if (raw.op !== 'genotype' || !isRec(raw.result)) {
    if (raw.op === 'genotype') acknowledge(raw, false, 'The notebook sent no genotype result.');
    return null;
  }
  const result = raw.result as unknown as GenotypeResult;
  const title = typeof raw.title === 'string' && raw.title ? raw.title : 'genotype';
  if (raw.action === 'group') {
    const out = await runGenotypeAction({ action: 'group', origin: 'genotype', result, title });
    acknowledge(raw, out.ok, out.ok ? null : out.message);
    return out.ok ? null : out.message;
  }
  if (raw.action === 'split') {
    const keys = Array.isArray(raw.group_keys) ? raw.group_keys.filter((k): k is string => typeof k === 'string') : [];
    const split = pooledSplitGrouping(result, title);
    const rows = variantSplitRows(split, split.groups.filter(g => g.kind === 'group').length)
      .map(r => ({ ...r, checked: r.kind === 'group' && r.groupKeys.some(k => keys.includes(k)) }));
    const out = openSplitPanels(split, rows, splitSourcePanels(split), SPLIT_HARD_LIMIT);
    const message = 'error' in out ? out.error : null;
    // What opened: the split's panels and the groups they show (a requested group with no reads opens none, Codex
    // audit 63 m2 #10), not what was asked.
    const opened = 'groupId' in out ? useBrowserStore.getState().panels.filter(p => p.readSubset?.groupId === out.groupId) : [];
    const openedKeys = [...new Set(opened.flatMap(p => p.readSubset?.rule?.groupKeys ?? []))];
    acknowledge(raw, !message, message, { panel_ids: opened.map(p => p.id), group_keys: openedKeys, requested_keys: keys,
      ...('groupId' in out ? { split_id: out.groupId } : {}) });
    useGenotypeStore.getState().note({ origin: 'genotype', action: 'split', title, at: Date.now(),
      message: message ?? `Opened the panels of ${openedKeys.length} genotype group${openedKeys.length === 1 ? '' : 's'} by ${title} (from Python).` });
    return message;
  }
  return null;
}

/** Each open dataset's reference (its panel's own genome; null the main one) and each reference's pools: Find's and
 *  Inspect's (`find`) and Genotype's selected-variants pool (`genotype`), as the tab pools them (Codex audit 63 D-14). */
function pools(s: ReturnType<typeof useBrowserStore.getState>): { dataset_genomes: Record<string, string | null>; pools: Record<string, { find: string[]; genotype: string[]; view?: { chrom: string; start: number; end: number } }> } {
  const ids = [...new Set(s.panels.filter(p => p.contentType === 'dataset' && p.datasetId && !p.altAllele).map(p => p.datasetId!))];
  const dataset_genomes = Object.fromEntries(ids.map(id => [id, variantGenome(id)]));
  const genomes = [...new Set<string | null>([null, ...Object.values(dataset_genomes)])];
  return { dataset_genomes, pools: Object.fromEntries(genomes.map(g => [g ?? '', {
    find: poolDatasets(s.panels, s.datasets, d => d.id, g).map(d => d.id), genotype: openReadDatasets(g),
    // (the view Genotype reads a pool on a panel's own reference in: its first member's, genotypeReadScope; G3 #14)
    ...(g && openReadDatasets(g).length ? { view: (({ chrom, start, end }) => ({ chrom, start, end }))(genotypeReadScope(openReadDatasets(g), g)) } : {}) }])) };
}

/** The reference and view Find reads in (FindTab's scope: the tab's dataset's panel, its own genome), so the notebook's
 *  find_variants and quantify_variant default to them rather than the main view (Codex audit 63 G4 #6). */
function findScope(s: ReturnType<typeof useBrowserStore.getState>, wanted: string | undefined): { dataset: string; genome: string | null; chrom: string; start: number; end: number } | null {
  const id = chooseDataset(wanted, variantDatasets(s.panels, s.datasets));
  if (!id) return null;
  const t = svScanTarget(s, id);
  return { dataset: id, genome: t.genome ?? null, chrom: t.chrom, start: Math.floor(t.start), end: Math.ceil(t.end) };
}

/** Each dataset's reads as Genotype groups them when it is the only one pooled (genotypeReadScope: its SV combo panel,
 *  a split panel's source; Codex audit 63 G3 #15), so a one-dataset notebook Genotype reads the same cohort. */
function singleGenotypeScope(s: ReturnType<typeof useBrowserStore.getState>): Record<string, { read_ids: string[]; chrom: string }> {
  const out: Record<string, { read_ids: string[]; chrom: string }> = {};
  for (const d of s.datasets) {
    const t = genotypeReadScope([d.id]);
    const ids = t.readIds?.[d.id];
    if (ids !== undefined) out[d.id] = { read_ids: [...ids], chrom: t.chrom };
  }
  return out;
}

function readScope(s: ReturnType<typeof useBrowserStore.getState>): Record<string, { read_ids: string[]; chrom: string }> {
  const out: Record<string, { read_ids: string[]; chrom: string }> = {};
  for (const d of s.datasets) {
    const t = variantScanTarget(s, d.id);
    // (the reads the browser's analyses read: a selected insert-expanded split panel's for the dataset it was split from)
    const ids = displayedReadIds(s, d.id);
    if (ids !== undefined) out[d.id] = { read_ids: [...ids], chrom: t.chrom };
  }
  return out;
}

/** The panel's state as the notebook reads it (get_variants_state). */
export function variantsSnapshot(): Rec {
  const s = useBrowserStore.getState();
  const raw = variantsPanelState();
  const st = normalizeVariantsState(raw);
  const g = genotypeOptions(raw);
  return {
    open: s.panels.some(p => p.contentType === VARIANTS_PANEL),
    tab: st.tab, find_kind: st.findKind, view: st.inspect.view, focus: st.focus ?? null,
    policy: { ...st.policy },
    genotype: { source: g.source, require_all: g.requireAll, min_fraction: g.minFraction, label_h1h2: g.labelH1H2 },
    params: { ...st.params }, passing_only: st.passingOnly,
    conflict_options: s.svConflictOptions ?? null,
    classic: variantsClassic(),
    // The read filters every Variants request carries (signalFilterUrl's query: Min footprints, footprint quality,
    // duplicates / QC-fail, uncalled reads, Spanning, signal filters): BrowserClient._variants_reads starts from
    // these, so the notebook's scans and Find use the reads this tab shows (audit 63 D-8).
    read_query: Object.fromEntries(signalFilterParams(new URLSearchParams())),
    // What the tab did with the notebook's Group / Split operations (audit 63 D-24).
    ops: variantsOpAcks(),
    // Each dataset's selected panel's read scope where it is a subset (Keep only, a split panel; [] an empty one):
    // the reads the panel's SNP scan and Genotype read (scanTarget.ts variantScanTarget). scan_snps and
    // genotype_groups inherit it; Find stays pooled, as the tab's (Codex audit 63 m2 #6).
    read_scope: readScope(s),
    // each dataset's panel view (Inspect judges Spanning reads only on it, never on its padded lookup; G5 #14)
    dataset_views: Object.fromEntries(s.datasets.map(d => { const v = datasetPanelView(s, d.id);
      return [d.id, { chrom: v.chrom, start: Math.floor(v.start), end: Math.ceil(v.end) }]; })),
    genotype_read_scope: singleGenotypeScope(s),
    // each dataset's selected panel's DAF strand where it shows one (CT / GA): scan_snps, genotype_groups and Find
    // read that strand's reads, as the tab's requests (3.1.4 merge Codex #5)
    strands: strandsByDataset(s, s.datasets.map(d => d.id)),
    find_scope: findScope(s, st.datasetId),
    // SNPs ticked only in the SNP channel (or the classic tab): Genotype's inputs too, so the notebook's genotype_groups
    // reads them as the tab does (genotypeInputs; Codex audit 63 G4 #11).
    snp_ticks: st.selected.map(id => ({ id, chroms: st.selectedOn[id] ?? [], datasets: (raw as { selectedIn?: Record<string, string[]> }).selectedIn?.[id] ?? [] })),
    ...pools(s),
  };
}
