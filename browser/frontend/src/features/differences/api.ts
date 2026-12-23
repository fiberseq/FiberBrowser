import { useBrowserStore } from '../../stores/browserStore';
import { differenceSpanView } from '../liveLift/api';
import { analysisMinMapq } from './displayOptions';
import { fetchJson } from '../../api/sharedFetch';
import { displayedReadIds, strandsByDataset } from '../variants/scanTarget';
import { hiddenReadsByDataset } from '../../utils/hiddenReads';
import type { MoleculeEnvelope, MoleculeCall } from './contracts';
import type { LiveLiftInsertion, CompactRead } from '../../components/tracks/read-track/types';
import type { DifferenceExpansion } from './axis';

/** Displayed panel cohort/strand/viewport carried by every Differences workspace request (inspect,
 *  observations, alternate-blocks, sequence) so every operation shares the displayed read set. */
export function differenceCohortParams(datasetId: string, chrom: string, panelId?: string | null): Record<string, unknown> {
  const s = useBrowserStore.getState();
  const view = differenceSpanView(datasetId, chrom, s, panelId);
  const readIds = displayedReadIds(s, datasetId);
  const hidden = hiddenReadsByDataset(s)[datasetId];
  const panel = panelId ? s.panels.find(p => p.id === panelId) : undefined;
  const strand = panel?.strand === 'CT' || panel?.strand === 'GA'
    ? panel.strand
    : strandsByDataset(s, [datasetId])[datasetId];
  return {
    ...(view ? { view } : {}),
    ...(readIds ? { read_ids: readIds } : {}),
    ...(hidden?.length ? { hidden_reads: [...hidden].sort() } : {}),
    ...(strand ? { strand } : {}),
  };
}

export interface FrozenTarget {
  target_id: string; revision: number; target_type: 'geometry' | 'exact'; chrom: string;
  ref_start: number; ref_end: number; alt_bp: number;
  candidates?: Record<string, string | null>; competition_complete?: boolean;
}
export interface EvidencePolicy { include_duplicates: boolean; include_putative: boolean; include_conflicting: boolean; include_ambiguous: boolean;
  /** The toolbar's Show QC-fail reads (incl. FiberHMM chimeras); requests send the current toggle when it is absent. */
  include_qcfail?: boolean }
export const DEFAULT_EVIDENCE_POLICY: EvidencePolicy = { include_duplicates: false, include_putative: true, include_conflicting: false, include_ambiguous: false };
export interface WorkspaceQuery {
  dataset_id: string; chrom: string; start: number; end: number; target: FrozenTarget;
  layer_options?: {min_fp_quality?:number;ml_threshold?:number;infer_legacy_layers?:boolean;legacy_nuc_min_size?:number};
  analysis_scope?: 'native_only' | 'lifted_only' | 'combined'; native_dataset_id?: string;
}
export interface WorkspaceCalls {
  schema_version: 'differences:v1'; membership: MoleculeEnvelope['membership'];
  analysis_scope: 'native_only' | 'lifted_only' | 'combined';
  targets: { target: FrozenTarget; calls_by_molecule: Record<string, MoleculeCall>; counts: number[]; geometry_counts: number[]; sequence_unresolved_count: number }[];
  evidence_policy: EvidencePolicy; policy?: unknown; scope: Record<string, unknown>;
  status?: string; reason?: string;
}
export interface AlternateBlock extends LiveLiftInsertion {
  observation_role?: 'alternate' | 'reference' | 'other';
  alignment_id?: string; column_id: string; target_revision: number; row_id: string; record_id: string;
  read_bases: string; read_bases_length: number; coverage: 'full' | 'partial';
}
export interface BlocksResponse { blocks?: AlternateBlock[]; complete?: boolean; status?: string; reason?: string }
export function inspectDifference(q: WorkspaceQuery, policy: EvidencePolicy, signal?: AbortSignal, panelId?: string | null): Promise<WorkspaceCalls> {
  const min_mapq = analysisMinMapq(useBrowserStore.getState());
  const cohort = differenceCohortParams(q.dataset_id, q.chrom, panelId);
  return fetchJson('/api/differences/inspect', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...q, include_qcfail: Boolean(useBrowserStore.getState().showQcFailReads), ...policy, policy: { min_mapq }, ...cohort }), signal });
}
export function getAlternateBlocks(q: WorkspaceQuery, rowIds: string[] | undefined, layers: string[], includeDuplicates: boolean, signal?: AbortSignal, observations=false, panelId?: string | null): Promise<BlocksResponse> {
  const cohort = differenceCohortParams(q.dataset_id, q.chrom, panelId);
  return fetchJson(observations ? '/api/differences/observations' : '/api/differences/alternate-blocks', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...q, row_ids: rowIds, layers, include_duplicates: includeDuplicates,
    include_qcfail: Boolean(useBrowserStore.getState().showQcFailReads), ...cohort }), signal });
}

/** Enrichment is separate from reference rows and their coverage/caches. */
export async function enrichNativeRows(reads: CompactRead[], q: Omit<WorkspaceQuery, 'target'>,
  columns: DifferenceExpansion[], layers: string[], includeDuplicates: boolean, signal?: AbortSignal, layerOptions: WorkspaceQuery['layer_options']={}): Promise<CompactRead[]> {
  let result = reads;
  for (const c of columns) {
    if (signal?.aborted) return reads;
    const target: FrozenTarget = { target_id: c.ins_id, revision: c.targetRevision ?? 1, target_type: 'geometry', chrom: q.chrom,
      ref_start: c.ref_start ?? c.pos, ref_end: c.t_end ?? c.pos, alt_bp: c.selected_length ?? c.length };
    const ids = [...new Set(reads.map(r => r.id))];
    const batches: BlocksResponse[] = [];
    for (let i=0; i<ids.length; i+=500) {
      batches.push(await getAlternateBlocks({ ...q, target, layer_options:layerOptions }, ids.slice(i,i+500), layers, includeDuplicates, signal));
      if (signal?.aborted) return reads;
    }
    const response: BlocksResponse = { complete: batches.every(b => b.complete), blocks: batches.flatMap(b => b.blocks ?? []) };
    if (signal?.aborted || !response.complete) continue;
    const state = useBrowserStore.getState();
    const view = Object.keys(state.liveLiftExpansions).find(key => state.liveLiftExpansions[key]?.includes(c));
    const fullLength = Math.max(c.length, ...(response.blocks ?? []).map(b => b.length));
    if (view && fullLength <= 50_000 && fullLength > c.length) state.expandLiveLift(view, { ...c, selected_length: c.selected_length ?? c.length, length: fullLength });
    const byRow = new Map<string, AlternateBlock[]>();
    for (const block of response.blocks ?? []) {
      const key = JSON.stringify([block.row_id, block.record_id]);
      const matches = byRow.get(key) ?? [];
      matches.push(block); byRow.set(key, matches);
    }
    result = result.map(r => {
      const matching = (byRow.get(JSON.stringify([r.id, r.record_sha256])) ?? []).filter(b => !r.analysis_id || b.alignment_id === r.analysis_id);
      return matching.length === 1 ? { ...r, alternate_blocks: { ...r.alternate_blocks, [c.ins_id]: matching[0] } } : r;
    });
  }
  return result;
}

/** The lifted Reads lane's discovery body (/api/lift/analysis/summary): the read track's population, its duplicate /
 *  QC-fail toggles and, with Spanning reads only, the initiating panel's view (merge audit 63 Codex 321 r3 #3). */
export function readDiscoveryBody(datasetId: string, chrom: string, start: number, end: number, panelId?: string | null,
  s = useBrowserStore.getState()) {
  const view = differenceSpanView(datasetId, chrom, s, panelId);
  return { dataset_id: datasetId, chrom, start: Math.floor(start), end: Math.ceil(end), analysis_scope: 'lifted_only' as const,
    include_duplicates: Boolean(s.showDuplicateReads), include_qcfail: Boolean(s.showQcFailReads), ...(view ? { view } : {}),
    projection_policy: { min_mapq: analysisMinMapq(s) } };
}
