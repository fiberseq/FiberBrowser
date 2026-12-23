import { fetchJson } from './sharedFetch';
import { trackGenomeRequest, withDownloadToken } from '../stores/genomeDownloadStore';
import { confirmLargeDownload, type LargeDownloadInfo } from '../utils/downloadSize';

/** A pinned or recent genome (services/recent_genomes.py). */
export interface RecentGenome {
  key: string;
  kind: 'fasta' | 'registry';
  genome_id: string | null;
  assembly: string | null;
  name: string | null;
  fasta: string | null;
  fasta_name: string | null;
  gtf: string | null;
  gtf_name: string | null;
  gtf_exists: boolean;
  /** The FASTA is there (a registry genome: always; `cached` says whether it is downloaded). */
  exists: boolean;
  cached: boolean | null;
  /** Epoch seconds. */
  last_used: number | null;
  pinned: boolean;
}

export interface RecentGenomesListing {
  pinned: RecentGenome[];
  recent: RecentGenome[];
  max: number;
}

/** The genome-check offer: a pinned or recent genome that fits the data clearly better than the loaded one. */
export interface RecentGenomeMatch {
  key: string;
  label: string;
  pinned: boolean;
  fasta_name: string | null;
  gtf_name: string | null;
  matched: number;
  total: number;
  current_matched: number;
  /** "all 8 contigs match", "7 of 8 contigs match". */
  fit: string;
}

export interface RecentGenomeOpenResult {
  success: boolean;
  error?: string;
  missing?: boolean;
  already_loaded?: boolean;
  fasta_loaded?: boolean;
  fasta_path?: string | null;
  gtf_loaded?: boolean;
  gtf_error?: string;
  fasta_error?: string;
  genome_id?: string | null;
  gene_count?: number;
  needs_confirmation?: boolean;
  download?: LargeDownloadInfo;
  name?: string;
}

const BASE = '/api/recent_genomes';
const post = <T,>(path: string, body: unknown = {}) =>
  fetchJson<T>(`${BASE}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

export const getRecentGenomes = () => fetchJson<RecentGenomesListing>(BASE);
export const removeRecentGenome = (key: string) => post<RecentGenomesListing>('/remove', { key });
export const clearRecentGenomes = () => post<RecentGenomesListing>('/clear');
export const pinRecentGenome = (key: string, pinned: boolean) => post<RecentGenomesListing>('/pin', { key, pinned });
export const reorderPinnedGenomes = (keys: string[]) => post<RecentGenomesListing>('/reorder', { keys });

/** Load it in one step (a registry genome's download over the warning size asks first, as a genome load does). */
export async function openRecentGenome(key: string, options: { confirmLarge?: boolean } = {}): Promise<RecentGenomeOpenResult> {
  // A registry genome's open may download it: the download card shows it (stores/genomeDownloadStore).
  const genomeId = key.startsWith('registry:') ? key.slice('registry:'.length) : null;
  const open = (body: Record<string, unknown>) => trackGenomeRequest(genomeId, 'genome', token => post<RecentGenomeOpenResult>(withDownloadToken('/open', token), body));
  // ``confirmLarge``: the user asked for this download already (Load genes after a declined annotation).
  if (options.confirmLarge) return open({ key, confirm_large: true });
  const res = await open({ key });
  if (!res?.needs_confirmation || !res.download) return res;
  if (confirmLargeDownload(res.name || key, res.download)) return open({ key, confirm_large: true });
  const declined = 'Not downloaded: over the download warning size';
  // The sequence loaded and only the annotation waited (as loadGenome): the genome is open without its annotation,
  // and the browser must take its assembly (audit 63 g1/e5: never keep the previous genome's view over it).
  if (res.fasta_loaded) return { ...res, success: true, needs_confirmation: false, gtf_loaded: false, gtf_error: declined };
  return { ...res, success: false, error: declined };
}
