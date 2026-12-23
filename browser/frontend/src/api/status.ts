import type { PrimerConfigResponse } from './primers';
import { fetchJson } from './sharedFetch';
import { noteServerReference, type ServerReference } from '../utils/referenceContract';

const API_BASE = '/api';

export interface StatusResponse {
  datasets: number;
  has_gtf: boolean;
  gene_count: number;
  track_count: number;
  chroms: number;
  primers_enabled?: boolean;
  primer_config?: PrimerConfigResponse;
  initial_position?: { chrom: string; start: number; end: number; gene_name: string } | null;
  config?: { prefetch_multiplier: number };
  has_fasta?: boolean;
  fasta_path?: string | null;
  fasta_error?: string | null;
  current_genome?: string | null;
  /** The reference loaded now is the one given on the command line (--fasta). */
  startup_reference?: boolean;
  has_fire?: boolean;
  public_mode?: boolean;
  /** Datasets that don't fit the loaded genome (then no initial_position is sent). */
  genome_mismatch?: { dataset_ids: string[]; message: string | null } | null;
  /** The server's active reference (services/reference_contract.py). */
  reference?: ServerReference;
  /** Content-derived SHA-256 sequence identity digest of the active FASTA (R15-H07). */
  reference_sequence_digest?: string | null;
  /** Current monotonic workspace generation for authoritative initial adoption. */
  workspace_generation?: number;
}

export async function getStatus(initialPosition = true, options?: { signal?: AbortSignal }): Promise<StatusResponse> {
  const status = await fetchJson<StatusResponse>(
    `${API_BASE}/status${initialPosition ? '' : '?initial_position=false'}`,
    options?.signal ? { signal: options.signal } : undefined,
  );
  noteServerReference(status?.reference, status?.reference_sequence_digest);    // its sequence token & digest, when it is the reference the page shows
  return status;
}
