import type { BrowserState } from '../../stores/browserStore';
import { datasetPanelView, targetPanelView } from '../../utils/panelScope';
import { clusterWindows, windowReadIds, windowScope } from '../../utils/clusterTargets';
import type { ScanTarget } from './api';
import { effectiveSignalFilters } from '../../utils/signalFilters';
import { hiddenReadsByDataset } from '../hub/selectionParity';

/** The reads hidden with Hide read in any of the dataset's panels (the hub / Variants rule), sorted; [] none. */
export function variantHiddenReads(s: BrowserState, datasetId: string): string[] {
  return hiddenReadsByDataset(s)[datasetId] ?? [];
}

/** A dataset can have several views: scan the selected one, retaining its reference, DAF strand, and read cohort. */
export function variantScanTarget(s: BrowserState, datasetId: string, panelId?: string): ScanTarget {
  const view = panelId ? targetPanelView(s, panelId) : datasetPanelView(s, datasetId);
  const panel = s.panels.find(p => p.id === view.panelId);
  const strand = panel?.strand === 'CT' || panel?.strand === 'GA' ? panel.strand : undefined;
  const own = clusterWindows({ ...s, panels: s.panels.filter(p => p.id === view.panelId), selectedDatasets: new Set() }, [datasetId])[0];
  const sc = windowScope(own);
  const hasRestriction = sc.readIds !== undefined || Boolean(sc.filterGroups?.length) || Boolean(sc.excludeReadIds?.length);
  return {
    datasetId, chrom: view.chrom, start: Math.floor(view.start), end: Math.ceil(view.end),
    ...(view.genome ? { genome: view.genome } : {}),
    ...(strand ? { strand } : {}),
    ...(sc.readIds !== undefined ? { readIds: sc.readIds } : {}),
    ...(sc.exactReadIds ? { exactReadIds: true } : {}),
    ...(sc.filterGroups?.length ? { filterGroups: sc.filterGroups } : {}),
    ...(sc.excludeReadIds?.length ? { excludeReadIds: sc.excludeReadIds } : {}),
    ...(variantHiddenReads(s, datasetId).length ? { hiddenReadIds: variantHiddenReads(s, datasetId) } : {}),
    ...(hasRestriction && own ? { panelKey: own.result_key } : {}),
  };
}


/**
 * The panel the SVs tab lists SVs for: the dataset's selected panel or, when that is a "Split into panels" panel, the
 * panel it was split from (all the reads the split was made from). After a split by an SV the selected panel is the
 * Reference one (no carriers) or the Carriers opened with the insert expanded (a dataset of its own, without the
 * insertion): either way the tab still lists the SV that was split and its carriers.
 */
export function svSourcePanel(s: BrowserState, datasetId: string): { datasetId: string; panelId: string } | null {
  const own = s.panels.find(p => p.id === datasetPanelView(s, datasetId).panelId);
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
    ...(variantHiddenReads(s, source.datasetId).length ? { hiddenReadIds: variantHiddenReads(s, source.datasetId) } : {}),
  };
}


/** Read predicates and replaced source files must not share a cached scan. */
export function variantScanIdentity(s: BrowserState, datasetId: string): string {
  const dataset = s.datasets.find(d => d.id === datasetId);
  // The signal filters requests apply (none without a signal-tagged dataset), not the saved ones (merge audit 63 Codex 321 r2 #11).
  // (and the reads hidden with Hide read: another read set, never another's cached scan; Codex 32 r3 #3)
  return JSON.stringify([dataset?.source_identity ?? dataset?.paths ?? dataset?.path ?? '', s.fastaPath ?? '', effectiveSignalFilters(s),
    variantHiddenReads(s, datasetId)]);
}
