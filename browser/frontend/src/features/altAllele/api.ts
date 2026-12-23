import { fetchJson } from '../../api/sharedFetch';
import { useBrowserStore } from '../../stores/browserStore';
import { datasetHiddenJson } from '../insertion/datasetHidden';
import { displayedReadIds, strandsByDataset, variantScanTarget } from '../variants/scanTarget';
import { qualityFiltersCanDropReads } from '../variants/workspaceSettingsKey';
import type { Dataset } from '../../types/dataset';
import type { AltAlleleInfo, AltAlleleLayout } from './types';
import type { PanelGenomeInfo } from '../../api/panelGenomes';

/** POST /api/alt_allele/open (services/alt_allele.py). */
export interface AltAlleleRequest {
  dataset_id: string;
  chrom: string;
  ref?: number;
  length?: number;
  pos?: number;
  flank?: number;
  include_reference?: boolean;
  max_carriers?: number;
  include_duplicates?: boolean;
  include_qcfail?: boolean;
  read_ids?: string[];
  hidden_reads?: string[];
  strand?: 'CT' | 'GA';
  view?: [number, number];
}

export interface AltAlleleResponse {
  success: boolean;
  error?: string;
  dataset?: Dataset;
  genome?: PanelGenomeInfo;
  genome_key?: string;
  locus?: { chrom: string; start: number; end: number };
  layout?: AltAlleleLayout;
  alt_allele?: AltAlleleInfo;
  /** Built by this call (else its files were reused). */
  built?: boolean;
}

export async function openAltAllele(request: AltAlleleRequest): Promise<AltAlleleResponse> {
  return fetchJson<AltAlleleResponse>('/api/alt_allele/open', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(request),
  });
}

export interface InsertionClusterSummary {
  t: 'I';
  ref: number;
  len: number;
  carriers: number;
  clip_support?: number;
}

/** GET /api/insertions/clusters: the insertions (>= minLen) in a region of a BAM dataset. */
export async function insertionClustersInView(
  datasetId: string, chrom: string, start: number, end: number, minLen: number, panelId?: string,
): Promise<{ success: boolean; error?: string; clusters: InsertionClusterSummary[] }> {
  // The reads the panel shows rank the insertions (as the Insertions in view list): the duplicate / QC-fail toggles,
  // with Spanning reads only the molecules spanning this view, and never a read hidden with Hide read in the dataset
  // (merge audit 63 Codex 321 r3 #16).
  const st = useBrowserStore.getState();
  const hidden = datasetHiddenJson(datasetId, st);
  const panel = panelId ? st.panels.find(p => p.id === panelId) : undefined;
  const scoped = panel && panel.datasetId === datasetId ? variantScanTarget(st, datasetId, panel.id) : null;
  const readIds = scoped ? scoped.readIds : displayedReadIds(st, datasetId);
  const strand = scoped ? scoped.strand : strandsByDataset(st, [datasetId])[datasetId];
  const params = new URLSearchParams({
    chrom, start: String(Math.max(0, Math.floor(start))), end: String(Math.ceil(end)), dataset_id: datasetId, min_len: String(minLen),
    include_duplicates: String(Boolean(st.showDuplicateReads)), include_qcfail: String(Boolean(st.showQcFailReads)),
    ...((st.spanningOnly || qualityFiltersCanDropReads(st)) ? { view_start: String(Math.max(0, Math.floor(start))), view_end: String(Math.ceil(end)) } : {}),
    ...(hidden ? { hidden_reads: hidden } : {}),
    ...(readIds ? { read_ids: JSON.stringify(readIds) } : {}),
    ...(strand ? { strand } : {}),
  });
  return fetchJson(`/api/insertions/clusters?${params}`);
}
