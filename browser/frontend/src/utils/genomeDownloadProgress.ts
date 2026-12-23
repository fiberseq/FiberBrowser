/** What the genome download card says (components/genomeDownload/GenomeDownloadHost): pure, for tests. */
import type { GenomeDownloadProgress } from '../api/reference';
import type { JobProgress, JobState, JobStep } from '../components/controls/shared/JobStatus';
import type { GenomeRequestKind } from '../stores/genomeDownloadStore';

/** "12.3 MB", "850 KB" (decimal units, as the download size warning says them). */
export function formatTransfer(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 KB';
  if (bytes < 1e6) return `${Math.max(1, Math.round(bytes / 1e3))} KB`;
  if (bytes < 1e9) return `${(bytes / 1e6).toFixed(1)} MB`;
  return `${(bytes / 1e9).toFixed(2)} GB`;
}

export function formatRate(bytesPerSecond: number | null | undefined): string | null {
  if (bytesPerSecond == null || !Number.isFinite(bytesPerSecond) || bytesPerSecond <= 0) return null;
  if (bytesPerSecond < 1e6) return `${(bytesPerSecond / 1e3).toFixed(bytesPerSecond < 1e4 ? 1 : 0)} KB/s`;
  return `${(bytesPerSecond / 1e6).toFixed(1)} MB/s`;
}

export function genomeDownloadSteps(kind: GenomeRequestKind): JobStep[] {
  return kind === 'genes'
    ? [{ key: 'download', label: 'Download genes' }, { key: 'decompress', label: 'Decompress' }, { key: 'index', label: 'Index genes' }]
    : [{ key: 'sequence', label: 'Sequence' }, { key: 'sequence-index', label: 'Index sequence' },
      { key: 'genes', label: 'Genes' }, { key: 'index', label: 'Index genes' }];
}

function stepIndex(kind: GenomeRequestKind, p: GenomeDownloadProgress): number {
  const stage = p.stage;
  if (kind === 'genes') return stage === 'indexing' ? 2 : stage === 'decompressing' ? 1 : 0;
  if (p.item === 'genes') return stage === 'indexing' ? 3 : 2;
  return stage === 'indexing' || stage === 'decompressing' ? 1 : 0;
}

export interface GenomeDownloadView {
  state: JobState;
  stage: string;
  stepIndex: number;
  progress: JobProgress | null;
  message: string | null;
  /** The bar is filled by bytes of a known total. */
  determinate: boolean;
}

/** The card's state for this request's genome download. A status that is not running (none yet, or a previous run's)
 *  is this request starting: it may still be waiting for another load of the reference to finish. */
export function genomeDownloadView(genomeId: string, kind: GenomeRequestKind, p: GenomeDownloadProgress | null): GenomeDownloadView {
  const live = p != null && (p.state === 'running' || p.state === 'cancelling');
  if (!p || !live) {
    return { state: 'running', stage: 'Starting…', stepIndex: 0, progress: null, message: null, determinate: false };
  }
  const state: JobState = p.state === 'cancelling' ? 'cancelling' : 'running';
  const what = p.item === 'sequence' ? `${genomeId} sequence` : `${genomeId} genes`;
  const index = stepIndex(kind, p);
  if (p.stage === 'decompressing') return { state, stage: `Decompressing ${what}…`, stepIndex: index, progress: null, message: null, determinate: false };
  if (p.stage === 'indexing') {
    return { state, stage: p.item === 'sequence' ? `Indexing ${what}…` : 'Indexing genes…', stepIndex: index, progress: null, message: null, determinate: false };
  }
  if (p.stage !== 'downloading') return { state, stage: 'Starting…', stepIndex: index, progress: null, message: null, determinate: false };
  let host = '';
  try { host = p.url ? new URL(p.url).host : ''; } catch { host = ''; }
  const stage = `Downloading ${what}${host ? ` from ${host}` : ''}`;
  const done = Math.max(0, p.bytes ?? 0);
  const total = p.total ?? null;
  const rate = formatRate(p.rate);
  // A total the bytes outgrew (a wrong Content-Length) is not a share done.
  if (total != null && total > 0 && done <= total) {
    const mb = total >= 1e6;
    const scale = mb ? 1e6 : 1e3;
    const round = (n: number) => Math.round((n / scale) * 10) / 10;
    return {
      state, stage, stepIndex: index, determinate: true,
      progress: { fraction: done / total, completed: round(done), total: round(total), unit: mb ? 'MB' : 'KB' },
      // The bar's own line says the bytes of the total: this one says the rate.
      message: rate,
    };
  }
  return {
    state, stage, stepIndex: index, progress: null, determinate: false,
    message: `${formatTransfer(done)} received${rate ? ` · ${rate}` : ''} · size not given by the server`,
  };
}
