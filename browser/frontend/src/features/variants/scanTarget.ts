import type { BrowserState } from '../../stores/browserStore';
import { datasetPanelView, targetPanelView } from '../../utils/panelScope';
import { clusterWindows, windowReadIds, windowScope } from '../../utils/clusterTargets';
import type { ScanTarget } from './api';
import { hiddenReadsByDataset } from '../../utils/hiddenReads';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { effectiveSignalFilters } from '../../utils/signalFilters';

/** A dataset can have several views: scan the selected one, retaining its reference, DAF strand, and read cohort. */
export function variantScanTarget(s: BrowserState, datasetId: string, panelId?: string): ScanTarget {
  const view = panelId ? targetPanelView(s, panelId) : datasetPanelView(s, datasetId);
  const panel = s.panels.find(p => p.id === view.panelId);
  const strand = panel?.strand === 'CT' || panel?.strand === 'GA' ? panel.strand : undefined;
  const own = clusterWindows({ ...s, panels: s.panels.filter(p => p.id === view.panelId), selectedDatasets: new Set() }, [datasetId])[0];
  const sc = windowScope(own);
  const hasRestriction = sc.readIds !== undefined || Boolean(sc.filterGroups?.length) || Boolean(sc.excludeReadIds?.length);
  const hiddenIds = hiddenReadsByDataset(s)[datasetId] ?? [];
  return {
    datasetId, chrom: view.chrom, start: Math.floor(view.start), end: Math.ceil(view.end),
    ...(view.genome ? { genome: view.genome } : {}),
    ...(strand ? { strand } : {}),
    ...(sc.readIds !== undefined ? { readIds: sc.readIds } : {}),
    ...(sc.exactReadIds ? { exactReadIds: true } : {}),
    ...(sc.filterGroups?.length ? { filterGroups: sc.filterGroups } : {}),
    ...(sc.excludeReadIds?.length ? { excludeReadIds: sc.excludeReadIds } : {}),
    ...(hiddenIds.length ? { hiddenReadIds: [...hiddenIds].sort() } : {}),
    ...(hasRestriction && own ? { panelKey: own.result_key } : {}),
  };
}


/** {dataset: its selected panel's DAF strand} for the datasets whose panel shows one strand (3.1.4 merge Codex #5). */
export function strandsByDataset(s: BrowserState, datasetIds: readonly string[]): Record<string, 'CT' | 'GA'> {
  const out: Record<string, 'CT' | 'GA'> = {};
  for (const id of datasetIds) {
    const strand = variantScanTarget(s, id).strand;
    if (strand) out[id] = strand;
  }
  return out;
}

/**
 * A dataset's displayed reads for an analysis (its panel subset; [] an empty one; undefined: every read), on any
 * chromosome (a Keep only is a read set; Codex audit 63 G7 #5). A selected "Split into panels" panel with the insert
 * expanded (an alt-allele frame, a dataset of its own) shows reads of the dataset it was split from, by the same read
 * names: while it is selected, those are the source dataset's displayed reads (Find, Inspect, Genotype and Compare read
 * the split's source locus, svScanTarget, with exactly that panel's reads).
 */
export function displayedReadIds(s: BrowserState, datasetId: string): string[] | undefined {
  const expanded = selectedExpandedSplitOf(s, datasetId);
  if (expanded) return expanded;
  return variantScanTarget(s, datasetId).readIds;
}

/** The displayed reads of each of `datasets` that has a subset (sorted): what Find and Inspect send as `read_ids`. */
export function cohortReadIds(s: BrowserState, datasets: readonly string[]): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const id of datasets) {
    const ids = displayedReadIds(s, id);
    if (ids) out[id] = [...ids].sort();
  }
  return out;
}

/** The selected insert-expanded split panel (an alt-allele frame, a dataset of its own) whose reads were split from
 *  `datasetId`'s, if any: while it is selected its reads are that dataset's displayed reads. */
export function selectedExpandedSplitPanel(s: BrowserState, datasetId: string): BrowserState['panels'][number] | undefined {
  for (const id of s.selectedDatasets ?? []) {
    const panel = s.panels.find(p => p.id === id);
    if (!panel?.altAllele || !panel.readSubset || !panel.datasetId || panel.datasetId === datasetId) continue;
    if (splitSourceOf(s, panel)?.datasetId === datasetId) return panel;
  }
  return undefined;
}

function selectedExpandedSplitOf(s: BrowserState, datasetId: string): string[] | undefined {
  const panel = selectedExpandedSplitPanel(s, datasetId);
  if (!panel?.altAllele || !panel.readSubset || !panel.datasetId) return undefined;
  // Its split reads (read names of the source dataset) are kept under the key it had before the insert was expanded;
  // within them, the reads its own Keep only keeps, less the reads hidden in it with Hide read (Codex audit 63 G9 #2).
  const key = panel.altAllele.restore?.stateKey ?? panel.id;
  const split = useSplitPanelStore.getState().reads[key];
  const reads = split && (split.state === 'ready' || split.state === 'frozen') ? [...split.ids] : panel.readSubset.rule.readIds;
  if (!reads) return undefined;
  const own = variantScanTarget(s, panel.datasetId, panel.id).readIds;
  const keep = own ? new Set(own) : null;
  const hidden = new Set(hiddenReadsByDataset(s)[panel.datasetId] ?? []);
  return [...new Set(reads)].filter(id => (!keep || keep.has(id)) && !hidden.has(id));
}

/** A split cohort is selected for `datasetId`: one of its split panels, or an insert-expanded one split from it. */
export function splitCohortSelected(s: BrowserState, datasetId: string): boolean {
  return Boolean(svSourcePanel(s, datasetId) || selectedExpandedSplitPanel(s, datasetId));
}

/** The panel a split panel's reads were split from (following a split of a split), or null. */
function splitSourceOf(s: BrowserState, own: BrowserState['panels'][number] | undefined): { datasetId: string; panelId: string } | null {
  let panel = own;
  const seen = new Set<string>();
  while (panel?.readSubset && !seen.has(panel.id)) {
    seen.add(panel.id);
    const source = s.panels.find(p => p.id === panel!.readSubset!.sourcePanelId && p.contentType === 'dataset' && p.datasetId);
    if (!source) return null;
    panel = source;
  }
  return panel && panel !== own && panel.datasetId ? { datasetId: panel.datasetId, panelId: panel.id } : null;
}

/**
 * The panel whose locus the SVs are scanned at: the dataset's selected panel or, when that is a "Split into panels"
 * panel, the panel it was split from (the insert-expanded Carriers are a dataset of its own, without the insertion).
 * Find reads that locus with the selected split panel's reads only (displayedReadIds): the Reference panel's do not
 * carry the split insertion, the Carriers' do. (The 3.2.0 classic SVs tab reads it with every read.)
 */
export function svSourcePanel(s: BrowserState, datasetId: string): { datasetId: string; panelId: string } | null {
  return splitSourceOf(s, s.panels.find(p => p.id === datasetPanelView(s, datasetId).panelId));
}

/** What the SVs tab scans: a split panel's source panel, all its reads at its locus; else as variantScanTarget. */
export function svScanTarget(s: BrowserState, datasetId: string): ScanTarget {
  const source = svSourcePanel(s, datasetId);
  if (!source) return variantScanTarget(s, datasetId);
  const view = targetPanelView(s, source.panelId);
  const sourcePanel = s.panels.find(p => p.id === source.panelId);
  const strand = sourcePanel?.strand === 'CT' || sourcePanel?.strand === 'GA' ? sourcePanel.strand : undefined;
  return {
    datasetId: source.datasetId, chrom: view.chrom, start: Math.floor(view.start), end: Math.ceil(view.end),
    ...(view.genome ? { genome: view.genome } : {}),
    ...(strand ? { strand } : {}),
    ...((hiddenReadsByDataset(s)[source.datasetId] ?? []).length ? { hiddenReadIds: [...(hiddenReadsByDataset(s)[source.datasetId] ?? [])].sort() } : {}),
  };
}


/** Read predicates and replaced source files must not share a cached scan. */
export function variantScanIdentity(s: BrowserState, datasetId: string): string {
  const dataset = s.datasets.find(d => d.id === datasetId);
  // (the reads hidden with Hide read in its panels are another read set: a scan made before a Hide read is never
  // restored or accepted after it; Codex audit 63 G6 #3. Callers re-render on useReadActionsStore changes.)
  const hidden = hiddenReadsByDataset(s)[datasetId] ?? [];
  return JSON.stringify([dataset?.source_identity ?? dataset?.paths ?? dataset?.path ?? '', s.fastaPath ?? '',
    // the signal filters requests apply (none without a signal-tagged dataset), not the saved ones (merge audit 63 Codex 321 r2 #11)
    effectiveSignalFilters(s),
    ...(hidden.length ? [hidden] : [])]);
}
