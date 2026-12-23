/**
 * Find's row actions (3.2.1 V3): tick (the one selection), click (the focus, Inspect), and the row menu's Go to, Copy,
 * Group / Split, Genotype ›, Compare ›. Group and Split on an SV row run the one genotype action (V5,
 * genotypeActions.ts), whose one-variant case is the SV split (as the 3.2.0 SVs tab's row buttons did).
 */
import { useBrowserStore } from '../../stores/browserStore';
import type { FeatureRef } from '../../stores/featureStore';
import { svAlleleAction } from './genotypeActions';
import { aliasesOfRow, compareAliasIdentity } from './compare/compareModel';
import { genotypeOptions, genotypePatch, snpIdOfRef } from './genotypeModel';
import { snpIdInserted, snpIdNames } from './variantRefIdentity';
import { targetForCluster } from '../insertion/insertionLensModel';
import { openInsertionLens } from '../insertion/insertionLensTarget';
import { useEvidenceSubject } from './inspectEvidence';
import { SV_GROUP_SPLIT_NOTE, svFeatureIs } from './svFeatures';
import { svSourcePanel } from './scanTarget';
import { panelForDataset } from './useSnpScan';
import {
  rowLabel, rowPosition, rowRef, rowRefKind, refIsRow, snpAliasOf, svAliasOf, VARIANT_REF_KINDS, type FindRow, type PoolDataset,
} from './findModel';
import { sameChrom } from '../../utils/chromAliases';
import { showVariantsPlace, ticksOn, updateVariantsState, variantsPanelState, withTicksOn, type EvidencePolicy, type VariantRef } from './variantsState';

/** The read panel an SV row's reads are grouped in: the split's source panel after a split, else the dataset's. */
function svPanel(datasetId: string) {
  const s = useBrowserStore.getState();
  const source = svSourcePanel(s, datasetId);
  return (source ? s.panels.find(p => p.id === source.panelId) : undefined) ?? panelForDataset(s.panels, datasetId);
}

/**
 * Whether the row is ticked (in the one selection; a SNP row also by the SNP selection the channel and Genotype read).
 * `rows`: the rows listed (a ref is the row it resolves to among them: variantRefIdentity.ts). A SNP id held by a SNP
 * ref of the selection is that ref's (its dataset's: two unknown-base insertions share a 3.2.0 id, Codex r3 HIGH 2); a
 * SNP ticked only in the SNP channel ticks every row of its id, as in 3.2.0.
 */
export function rowSelected(row: FindRow, pool: PoolDataset[], selected: VariantRef[], snpIds: readonly string[],
  rows: readonly FindRow[] = [row], ticksIn: Readonly<Record<string, readonly string[]>> = variantsPanelState()?.selectedIn ?? {}): boolean {
  if (selected.some(f => VARIANT_REF_KINDS.includes(f.kind) && refIsRow(f, row, pool, svFeatureIs, rows))) return true;
  const snp = rowRefKind(row) === 'snp' ? snpAliasOf(row, pool) : null;
  if (!snp) return false;
  // (Only an insertion id without bases is shared by different variants: a SNV's or known bases' id is one variant in
  // every dataset, ticked wherever it is listed, as in 3.2.0.)
  const shared = snp.id.split(':')[1] === 'ins' && !snpIdInserted(snp.id);
  const held = shared && selected.some(f => (f.kind as string) === 'var-snp' && snpIdNames(snpIdOfRef(f) ?? '', snp.id));
  // (a channel tick of a shared id is its dataset's row only, when the tick names it: G4 #11)
  return !held && snpIds.some(id => snpIdNames(id, snp.id) && (!shared || !ticksIn[id]?.length || ticksIn[id].includes(snp.datasetId)));
}

/** Tick: add the row to the one selection, or take it out. A SNP row also joins the SNP selection (`variants.selected`). */
export function toggleRow(row: FindRow, pool: PoolDataset[], rows: readonly FindRow[] = [row]): void {
  const st = useBrowserStore.getState();
  const kind = rowRefKind(row);
  const snp = kind === 'snp' ? snpAliasOf(row, pool) : null;
  // (the SNP ticks of the row's chromosome: a SNP id ticked on another is another call, Codex audit 63 m1 #5)
  const ticks = variantsPanelState();
  const snpIds = ticksOn(ticks, row.chrom);
  const on = rowSelected(row, pool, st.selectedFeatures as VariantRef[], snpIds, rows);
  if (on) {
    st.setSelectedFeatures(st.selectedFeatures.filter(f => !(VARIANT_REF_KINDS.includes(f.kind) && refIsRow(f, row, pool, svFeatureIs, rows))));
    // (The SNP selection keeps an id another selected ref still holds: another dataset's call of the same id.)
    const still = useBrowserStore.getState().selectedFeatures.some(f => (f.kind as string) === 'var-snp' && snp && snpIdNames(snpIdOfRef(f) ?? '', snp.id)
      && (!f.chrom || !row.chrom || sameChrom(f.chrom, row.chrom)));
    if (snp && !still) updateVariantsState(withTicksOn(variantsPanelState(), row.chrom, snpIds.filter(id => !snpIdNames(id, snp.id))));
    return;
  }
  st.selectFeature(rowRef(row, pool), true);
  if (snp && !snpIds.includes(snp.id)) updateVariantsState(withTicksOn(variantsPanelState(), row.chrom, [...snpIds, snp.id]));
}

/**
 * Click: the row is the focus (`variants.focus`), Inspect shows it. An insertion of the SV row opens Inspect › Reads
 * (the insertion lens on that cluster); a deletion Inspect › Evidence on it; the rest Inspect with the focus set (V4
 * docks their Evidence and Graph views).
 */
export function inspectRow(row: FindRow, pool: PoolDataset[]): void {
  const focus = { ...rowRef(row, pool), label: rowLabel(row) };
  const sv = svAliasOf(row, pool);
  if (sv && sv.t === 'I') {
    // (with the row's own ref as the focus: a replacement's span, its pooled rules, G5 #11)
    openInsertionLens(targetForCluster(sv, sv.datasetId, row.chrom), undefined, focus);
    return;
  }
  if (sv) { inspectRowEvidence(row, pool); return; }
  const graphOnly = row.seen_as.length === 1 && row.seen_as[0] === 'graph';
  showVariantsPlace({ tab: 'inspect', view: graphOnly ? 'graph' : 'evidence' }, { focus });
}

/** Inspect › Evidence on an SV row (3.2.0's "Inspect difference": the Difference inspector's subject until V4 docks it). */
export function inspectRowEvidence(row: FindRow, pool: PoolDataset[]): void {
  const sv = svAliasOf(row, pool);
  const focus = { ...rowRef(row, pool), label: rowLabel(row) };
  if (sv) {
    useEvidenceSubject.getState().set({ cluster: { id: sv.id, t: sv.t, ref: sv.ref, len: sv.len, end: sv.end ?? (sv.t === 'D' ? sv.ref + sv.len : sv.ref),
      ref_len: sv.ref_len, alt_len: sv.alt_len }, datasetId: sv.datasetId, chrom: row.chrom, panelId: svPanel(sv.datasetId)?.id });
  }
  showVariantsPlace({ tab: 'inspect', view: 'evidence' }, { focus });
}

/** Inspect › Reads on an SV row's insertion (3.2.0's "Open in lens" on the SVs tab). */
export function inspectRowReads(row: FindRow, pool: PoolDataset[]): void {
  const sv = svAliasOf(row, pool);
  if (sv && sv.t === 'I') openInsertionLens(targetForCluster(sv, sv.datasetId, row.chrom), undefined, { ...rowRef(row, pool), label: rowLabel(row) });
}

/** Go to: the view centred on the variant (its span with a margin, at least 2 kb). */
export function goToRow(row: FindRow): void {
  const span = Math.max(1, row.end - row.start);
  const w = Math.max(2_000, Math.ceil(span * 1.5));
  const mid = (row.start + Math.max(row.end, row.start + 1)) / 2;
  const start = Math.max(0, Math.round(mid - w / 2));
  useBrowserStore.getState().setViewport(row.chrom, start, start + w);
}

/** Copy: "INS +296 bp chr7:1,204,161 (chr7|ins|1204160|…)". */
export function rowCopyText(row: FindRow): string {
  return `${rowLabel(row)}\t${row.chrom}:${rowPosition(row)}${row.end > row.start + 1 ? `-${row.end.toLocaleString()}` : ''}\t${row.variantKey}`;
}

/** Group in this panel / Split into panels… by an SV row's allele (the SV row menu's action). A notice, or null. */
export async function groupOrSplitSv(row: FindRow, pool: PoolDataset[], view: { start: number; end: number }, policy: EvidencePolicy,
  thenPanels: boolean): Promise<string | null> {
  const sv = svAliasOf(row, pool);
  if (!sv) return null;
  const p = svPanel(sv.datasetId);
  if (!p) return 'Open a read panel of this dataset first.';
  if (!thenPanels && p.collapsedBySplitGroup) return SV_GROUP_SPLIT_NOTE;
  const stateKey = p.stateKey ?? p.datasetId ?? p.id;
  // The one genotype action (V5): its one-variant case is this SV split.
  const out = await svAlleleAction(thenPanels ? 'split' : 'group', 'find', { stateKey, datasetId: sv.datasetId, chrom: row.chrom, viewStart: view.start,
    viewEnd: view.end, includePutative: policy.includePutative, includeAmbiguous: policy.includeAmbiguous, includeConflicting: policy.includeConflicting },
  { t: sv.t, ref: sv.ref, len: sv.len, ...(sv.end != null ? { end: sv.end } : {}) }, thenPanels ? p.id : undefined);
  if (!out.ok) return `Could not split the reads: ${out.error ?? out.message ?? ''}`;
  return out.message;
}

/** Genotype › with this row selected (and the selection kept). `rows`: the rows listed (as the table's ticks). */
export function genotypeOfRow(row: FindRow, pool: PoolDataset[], rows: readonly FindRow[] = [row]): void {
  if (!rowSelected(row, pool, useBrowserStore.getState().selectedFeatures as VariantRef[], ticksOn(variantsPanelState(), row.chrom), rows)) toggleRow(row, pool, rows);
  // Genotype's source back to the selected variants (variants.genotype, and 3.2.0's combo beside it).
  showVariantsPlace({ tab: 'genotype' }, genotypePatch({ ...genotypeOptions(variantsPanelState()), source: 'selected' }));
}

/** Compare › with this row as the focus (`ref`: the selected record of the row to focus, else its first pooled one). */
export function compareRow(row: FindRow, pool: PoolDataset[], ref?: VariantRef): void {
  // Compare's subject is this variant, with the row's per-dataset aliases (each dataset's own SV cluster or difference).
  // The aliases are bound to this focus (compareAliases ignores them once the focus is another variant).
  // The selected record's own ref from the row (its dataset first: its SV shape, key and records) when it is that record.
  const first = ref?.datasetId ? [...pool.filter(d => d.id === ref.datasetId), ...pool.filter(d => d.id !== ref.datasetId)] : pool;
  const own = rowRef(row, first);
  const focus = { ...(ref ? (sameRef(ref, own) ? { ...own, ...ref, svShape: ref.svShape ?? own.svShape, variantKey: ref.variantKey ?? own.variantKey,
    aliases: ref.aliases ?? own.aliases } : { ...ref, variantKey: ref.variantKey ?? own.variantKey, aliases: ref.aliases ?? own.aliases }) : own),
  label: ref?.label ?? rowLabel(row) };
  const compare = { ...(variantsPanelState()?.compare ?? {}), subject: 'variant', aliases: aliasesOfRow(row), aliasesFor: compareAliasIdentity(focus),
    dismissed: undefined };
  showVariantsPlace({ tab: 'compare' }, { focus, compare });
}

/** The kinds Compare measures (the rest of the selection, SNPs, are Genotype's). */
export const COMPARE_REF_KINDS = ['sv', 'var-diff', 'graph-bubble'];

/**
 * Which selected variant Compare measures: the focus when it is itself selected, else the first selected SV,
 * difference or graph bubble (CompareTab's fallback without a focus is the same first one). Null: none selected.
 */
export function compareSelectionRef(selected: readonly FeatureRef[], focus: VariantRef | undefined): VariantRef | null {
  const variants = selected.filter(f => COMPARE_REF_KINDS.includes(f.kind as string)) as VariantRef[];
  if (!variants.length) return null;
  return (focus ? variants.find(f => sameRef(f, focus)) : undefined) ?? variants[0];
}

/** One variant ref, in full (Codex r3 MED): kind, source, dataset, chromosome and id (an SV's id "I:1000:100" is a local
 *  id: in another dataset or on another chromosome it is another variant). */
function sameRef(a: VariantRef, b: VariantRef): boolean {
  return compareAliasIdentity(a) === compareAliasIdentity(b);
}

/**
 * The selection footer's Compare › (Codex r2 MED): the compared variant is the selection's (compareSelectionRef),
 * never an older focus left by Inspect (only SNPs selected: the first SNP; none: no focus). Its Find row, when shown, goes through compareRow (focus and the row's
 * per-dataset aliases together); else the ref alone is the focus.
 */
export function compareSelection(rows: readonly FindRow[], pool: PoolDataset[]): void {
  const st = useBrowserStore.getState();
  const focus = variantsPanelState()?.focus as VariantRef | undefined;
  const ref = compareSelectionRef(st.selectedFeatures, focus);
  const compare = { ...(variantsPanelState()?.compare ?? {}), subject: 'variant', dismissed: undefined };
  if (!ref) {
    // Only SNPs selected: the first one (Compare says a SNP's reads are grouped on Genotype), never an older focus.
    const snp = st.selectedFeatures.find(f => (f.kind as string) === 'var-snp') as VariantRef | undefined;
    // Its Find row first, as the row menu's Compare (Codex audit 63 G5 #22): a merged SNP / lift difference / SV row
    // compares through its comparable alias; only a SNP with no such row is the SNP-only refusal.
    const snpRow = snp ? rows.find(r => refIsRow(snp, r, pool, svFeatureIs, rows)) : undefined;
    if (snp && snpRow) { compareRow(snpRow, pool, snp); return; }
    // A SNP ticked only in the SNP channel (no feature ref): its Find row, by the tick's id (G6 #18).
    // (on the chromosome and in the dataset it was ticked in, as the table's ticks; only an unambiguous row: G7 #12)
    if (!snp) {
      const v = variantsPanelState() as { selected?: string[]; selectedOn?: Record<string, string[]>; selectedIn?: Record<string, string[]> } | undefined;
      const ticks = v?.selected ?? [];
      const hits = rows.filter(r => r.aliases.some(a => {
        if (a.source !== 'snp' || !ticks.includes(String(a.id))) return false;
        const on = v?.selectedOn?.[String(a.id)], ins = v?.selectedIn?.[String(a.id)];
        return (!on?.length || on.some(c => sameChrom(c, r.chrom))) && (!ins?.length || ins.includes(String(a.dataset)));
      }));
      if (hits.length === 1) { compareRow(hits[0], pool); return; }
    }
    showVariantsPlace({ tab: 'compare' }, { focus: snp, compare: { ...compare, aliases: undefined, aliasesFor: undefined } });
    return;
  }
  const row = rows.find(r => refIsRow(ref, r, pool, svFeatureIs, rows));
  // The selected ref itself is the focus (never the row's first pooled record, never an older focus), with its row's
  // per-dataset aliases bound to it.
  if (row) { compareRow(row, pool, ref); return; }
  // (No row shown for it: the ref itself; when it is the focus already, its bound aliases kept.)
  // (The focus object itself: a restored selection ref may lack what the focus keeps, e.g. a replacement's shape.)
  if (focus && sameRef(ref, focus)) { showVariantsPlace({ tab: 'compare' }, { focus, compare }); return; }
  showVariantsPlace({ tab: 'compare' }, { focus: ref, compare: { ...compare, aliases: undefined, aliasesFor: undefined } });
}

