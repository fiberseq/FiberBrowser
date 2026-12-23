/**
 * Registry genome requests that may download (a genome load, "Reset to hg38 genes", a recent genome's open, a panel
 * genome's attachment): pending while their blocking request runs. GenomeDownloadHost shows the newest one's
 * download (services/download_progress.py: bytes, total, rate, stage) with Cancel; the request's own answer says how
 * it ended.
 */
import { create } from 'zustand';

export type GenomeRequestKind = 'genome' | 'genes';

export interface PendingGenomeRequest {
  id: number;
  genomeId: string;
  /** A whole genome (sequence, then genes) or its annotation only. */
  kind: GenomeRequestKind;
  startedAt: number;
  /** The request's ``download_token``: the card's progress and Cancel name this request's run, never a later one. */
  token: string;
}

interface GenomeDownloadState {
  pending: PendingGenomeRequest[];
}

export const useGenomeDownloadStore = create<GenomeDownloadState>(() => ({ pending: [] }));

let nextId = 1;

const newToken = () => `fb-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;

/** ``url`` with the request's ``download_token`` (none: as it is). */
export function withDownloadToken(url: string, token: string | null | undefined): string {
  return token ? `${url}${url.includes('?') ? '&' : '?'}download_token=${encodeURIComponent(token)}` : url;
}

/** Run ``request`` (a registry genome's blocking request) as pending: the host shows its download while it runs.
 *  ``request(token)`` sends ``token`` as its ``download_token`` (withDownloadToken). */
export async function trackGenomeRequest<T>(genomeId: string | null | undefined, kind: GenomeRequestKind,
  request: (token: string | null) => Promise<T>): Promise<T> {
  if (!genomeId) return request(null);
  const entry: PendingGenomeRequest = { id: nextId++, genomeId, kind, startedAt: Date.now(), token: newToken() };
  useGenomeDownloadStore.setState(s => ({ pending: [...s.pending, entry] }));
  try {
    return await request(entry.token);
  } finally {
    useGenomeDownloadStore.setState(s => ({ pending: s.pending.filter(p => p.id !== entry.id) }));
  }
}
