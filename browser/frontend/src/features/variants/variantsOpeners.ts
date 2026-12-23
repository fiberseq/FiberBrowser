/**
 * Opening Variants at one variant (3.2.1, CONTRACT §5; V4 routing). Every analysis action that inspects a variant
 * opens Variants docked at the matching Inspect view with the variant as `variants.focus` (when Variants is closed, the
 * action opens it):
 * - a difference or an SV inspected (⌘/Ctrl-click or right-click › Inspect on a difference or the SV row, Variants
 *   rows' Inspect difference, the Difference inspector's own buttons): Inspect › Evidence (inspectRoute.ts);
 * - a graph selection inspected (the graph's right-click › Inspect, ⌘/Ctrl-click): Inspect › Graph (or Reads + Graph
 *   when that is on show);
 * - a hub hit's link: an insertion opens Inspect › Reads (the insertion lens on it), a difference or another SV
 *   Inspect › Evidence, a graph bubble Inspect › Graph, a SNP Inspect (its allele counts).
 * The classic layout (`?variants_classic=1`) routes nothing: the floating inspectors show, as in 3.2.0.
 */
import { sameChrom } from '../../utils/chromAliases';
import { useBrowserStore } from '../../stores/browserStore';
import type { FeatureRef } from '../../stores/featureStore';
import { openInsertionLens } from '../insertion/insertionLensTarget';
import { targetForCluster } from '../insertion/insertionLensModel';
import { restorePanelFields } from '../panelMemory';
import type { InspectRequest } from '../differences/inspectRoute';
import { useDifferenceSelection, type DifferenceSelection } from '../differences/selectionStore';
import { selectNativeDifference } from '../differences/selection';
import { findLoadedDifference } from '../liveLift/differenceCache';
import { liveLiftViewKey } from '../liveLift/persistence';
import { useEvidenceSubject } from './inspectEvidence';
import { svClusterOfFeature, svFeatureRef, svOfFeature, type SvLike, type SvShape } from './svFeatures';
import { variantsClassic } from './variantsClassicFlag';
import { differenceRef, graphOpenRef, graphSelectionRef } from './variantsMigration';
import type { GraphQuantOpen } from '../graphPanel/carriers/store';
import type { GraphSelection } from '../graphPanel/inspection';
import { showVariantsPlace, useVariantsStore, variantsPanelState, VARIANTS_PANEL, type InspectView, type VariantRef, type VariantsTab } from './variantsState';

/** Variants open (opened now: its remembered state first, so the place and focus written next win). */
export function openVariantsDocked(): void {
  const before = useBrowserStore.getState().panels.some(p => p.contentType === VARIANTS_PANEL);
  useBrowserStore.getState().openAnalysisPanel(VARIANTS_PANEL as never);
  if (!before) restorePanelFields(VARIANTS_PANEL);
}

/** Open Variants docked at a place, with a focus. */
export function openVariantsAt(place: { tab: VariantsTab; view?: InspectView }, focus?: VariantRef): void {
  openVariantsDocked();
  showVariantsPlace(place, focus ? { focus } : {});
}

/** The SV a native (read-geometry) difference is, as the SV row and Find name it. A replacement is the SV of its longer
 * allele (the cluster's own rule: an insertion when more bases are inserted than deleted). */
export function svOfDifference(selection: Pick<DifferenceSelection, 'difference'>): SvLike {
  const d = selection.difference;
  if (d.kind === 'replacement' && d.alt_bp > d.ref_bp) return { t: 'I', ref: d.t_start, len: d.alt_bp };
  return d.kind === 'insertion' ? { t: 'I', ref: d.t_start, len: d.alt_bp } : { t: 'D', ref: d.t_start, len: Math.max(1, d.ref_bp) };
}

/** A native replacement's shape (its end and both allele sizes), else null. */
function shapeOfDifference(selection: Pick<DifferenceSelection, 'difference'>): SvShape | null {
  const d = selection.difference;
  return d.kind === 'replacement' && d.ref_bp > 0 && d.alt_bp > 0 ? { end: d.t_end, ref_len: d.ref_bp, alt_len: d.alt_bp } : null;
}

/**
 * Whether a focus already names this inspected difference (then the focus, and its label, are kept). An SV: the same
 * id, or exactly its t, ref and len (a read's own event of it); never a neighbour within the SV row's jitter rule, which
 * would keep another SV's evidence on show for this focus (Codex r1 HIGH 4).
 */
export function focusIsSelection(focus: VariantRef | undefined, selection: DifferenceSelection): boolean {
  if (!focus || focus.datasetId !== selection.datasetId) return false;
  // A lift difference by its id or one of its aliases (findLoadedDifference selects it by either).
  if ((focus.kind as string) === 'var-diff') return focus.id === selection.difference.id
    || Boolean(selection.difference.aliases?.includes(focus.id));
  const sv = svOfFeature(focus);
  if (!sv) return false;
  if (focus.id === selection.difference.id) return true;
  const other = svOfDifference(selection);
  return sv.t === other.t && sv.ref === other.ref && sv.len === other.len;
}

/** The focus an inspected difference gives: an SV ref on a native BAM (the SV row's), else the lift difference's. */
export function focusOfDifference(selection: DifferenceSelection): VariantRef | undefined {
  const dataset = useBrowserStore.getState().datasets.find(d => d.id === selection.datasetId);
  if (dataset?.data_type === 'bam') return svFeatureRef({ ...svOfDifference(selection), ...(shapeOfDifference(selection) ?? {}) }, selection.datasetId, selection.chrom);
  return differenceRef(selection as unknown as Record<string, unknown>);
}

/** The router (registered by register.tsx through differences/inspectRoute.ts). */
export function routeToVariantsInspect(request: InspectRequest): void {
  if (variantsClassic()) return;
  const current = variantsPanelState();
  if (request.kind === 'difference') {
    const keep = current?.focus && focusIsSelection(current.focus, request.selection) ? current.focus : undefined;
    openVariantsAt({ tab: 'inspect', view: 'evidence' }, keep ?? focusOfDifference(request.selection));
    return;
  }
  const view: InspectView = current?.inspect?.view === 'reads+graph' && current.tab === 'inspect' ? 'reads+graph' : 'graph';
  openVariantsAt({ tab: 'inspect', view }, graphSelectionRef(request.selection));
}

/** A lift difference this page has loaded, by a var-diff ref (the hub's hit id). */
function loadedDifference(focus: FeatureRef): DifferenceSelection | null {
  if (!focus.datasetId || !focus.chrom) return null;
  const s = useBrowserStore.getState();
  const liftKey = s.datasets.find(d => d.id === focus.datasetId)?.live_lift?.key ?? '';
  const difference = findLoadedDifference(focus.datasetId, liftKey, focus.chrom, { id: focus.id, hap: '', pos: focus.start ?? 0, kind: 'insertion' });
  const panel = s.panels.find(p => p.datasetId === focus.datasetId && p.contentType === 'dataset');
  if (!difference || !panel) return null;
  return { datasetId: focus.datasetId, panelId: panel.id, viewKey: liveLiftViewKey(panel), chrom: focus.chrom, difference };
}

/** Variants › Inspect on this variant. False: not one it can inspect (the caller opens the panel as before). */
export function inspectVariant(focus: FeatureRef | null | undefined): boolean {
  if (variantsClassic() || !focus) return false;
  if ((focus.kind as string) === 'graph-bubble') {
    openVariantsAt({ tab: 'inspect', view: 'graph' }, focus);
    return true;
  }
  if ((focus.kind as string) === 'var-snp') {
    openVariantsAt({ tab: 'inspect', view: 'reads' }, focus);
    return true;
  }
  if ((focus.kind as string) === 'var-diff') {
    // Selecting it routes here again (Evidence) and the hub's ref stays the focus. Not loaded: Evidence resolves it.
    openVariantsAt({ tab: 'inspect', view: 'evidence' }, focus);
    const selection = loadedDifference(focus);
    if (selection) useDifferenceSelection.getState().select(selection);
    return true;
  }
  const sv = svClusterOfFeature(focus);
  if (!sv || !focus.datasetId || !focus.chrom) return false;
  if (sv.t === 'I') {
    openInsertionLens(targetForCluster({ ref: sv.ref, len: sv.len }, focus.datasetId, focus.chrom));
    showVariantsPlace({ tab: 'inspect', view: 'reads' }, { focus });
    return true;
  }
  openVariantsAt({ tab: 'inspect', view: 'evidence' }, focus);
  // (The cluster with its shape: a replacement stays one, Codex r1 HIGH 2.)
  useEvidenceSubject.getState().set({ cluster: sv, datasetId: focus.datasetId, chrom: focus.chrom });
  selectNativeDifference(sv, focus.datasetId, focus.chrom);
  return true;
}

/** A SNP hit's payload (`{ snp, dataset, chrom, scan }`, var.snp): that scan's SNP as a var-snp focus. The payload's
 *  scan first, else a scan of its dataset and chromosome; a bare id (an older payload) only when one scan has it
 *  (Codex audit 63 D-17: never the first scan of any dataset or chromosome holding the id). */
export function snpFocus(id: string, where: { dataset?: string; chrom?: string; scan?: string } = {}): VariantRef | null {
  const { scans } = useVariantsStore.getState();
  const own = where.scan ? scans[where.scan] : undefined;
  const pool = own ? [own] : Object.values(scans).filter(s => (!where.dataset || s.dataset_id === where.dataset)
    && (!where.chrom || sameChrom(s.region.chrom, where.chrom)));
  const found = pool.flatMap(scan => scan.snps.filter(s => s.id === id).map(snp => ({ scan, snp })));
  const sites = new Set(found.map(f => `${f.scan.dataset_id}|${f.scan.region.chrom}`));
  if (!found.length || sites.size !== 1) return null;
  const { scan, snp } = found[found.length - 1];
  return { kind: 'var-snp' as VariantRef['kind'], source: `browser:snp:${scan.dataset_id}:${scan.scan_key}`, id,
    datasetId: scan.dataset_id, chrom: scan.region.chrom, start: snp.pos, end: snp.pos + (snp.kind === 'del' ? snp.length : snp.kind === 'ins' ? 0 : snp.length || 1),
    label: `SNP ${scan.region.chrom}:${(snp.pos + 1).toLocaleString()}` };
}

/** A hub hit's link payload (`{ focus }`: var.sv, var.diff, graph.bubble; `{ snp }`: var.snp): Variants › Inspect on it. */
export function openVariantsHitLink(payload: unknown): boolean {
  const p = payload as { focus?: FeatureRef; snp?: string; dataset?: string; chrom?: string; scan?: string } | null | undefined;
  if (p?.focus) return inspectVariant(p.focus);
  if (typeof p?.snp === 'string' && !variantsClassic()) {
    const focus = snpFocus(p.snp, { dataset: p.dataset, chrom: p.chrom, scan: p.scan });
    if (focus) return inspectVariant(focus);
  }
  return false;
}

/**
 * Graph Quantify opened (the insertion menu's "Quantify this insertion…", the graph inspector's Quantify, the
 * notebook): Variants › Compare docked on that insertion, its focus the graph selection's ref (the hub's identity of
 * the bubble), else the open card's. The classic layout routes nothing: the floating card shows, as in 3.2.0.
 */
export function routeToVariantsCompare(open: GraphQuantOpen, selection?: GraphSelection): void {
  if (variantsClassic()) return;
  const focus = (selection ? graphSelectionRef(selection) : undefined) ?? graphOpenRef(open);
  openVariantsAt({ tab: 'compare' }, focus);
  // (After the open: a Variants panel opened now has its remembered Compare settings restored first.)
  showVariantsPlace({ tab: 'compare' }, { compare: { ...(variantsPanelState()?.compare ?? {}), subject: 'graph', dismissed: undefined } });
}
