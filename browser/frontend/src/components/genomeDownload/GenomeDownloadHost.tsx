/**
 * The download of a registry genome request while it runs (a genome load, "Reset to hg38 genes", a recent genome's
 * open, a panel genome's attachment): the shared job card (JobStatus) with bytes, total, rate and the stage, and
 * Cancel. It polls /api/genome/download_progress while the request is pending (stores/genomeDownloadStore); the
 * request's own answer says how it ended, where it was asked from.
 */
import { useEffect, useState } from 'react';
import { cancelGenomeDownload, getGenomeDownloadProgress, type GenomeDownloadProgress } from '../../api/reference';
import { useGenomeDownloadStore } from '../../stores/genomeDownloadStore';
import { genomeDownloadSteps, genomeDownloadView } from '../../utils/genomeDownloadProgress';
import { JobStatus } from '../controls/shared/JobStatus';

/** How often the card asks for the download's progress (ms). */
export const GENOME_DOWNLOAD_POLL_MS = 500;

export function GenomeDownloadHost() {
  const pending = useGenomeDownloadStore(s => s.pending);
  const current = pending.length ? pending[pending.length - 1] : null;
  const [progress, setProgress] = useState<GenomeDownloadProgress | null>(null);
  const [cancelError, setCancelError] = useState<string | null>(null);

  useEffect(() => {
    setProgress(null);
    setCancelError(null);
    if (!current) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const poll = async () => {
      try {
        const next = await getGenomeDownloadProgress(current.genomeId, current.token);
        if (!stopped) setProgress(next);
      } catch {
        // Progress is optional information: the request goes on.
      }
      if (!stopped) timer = setTimeout(() => { void poll(); }, GENOME_DOWNLOAD_POLL_MS);
    };
    void poll();
    return () => { stopped = true; if (timer) clearTimeout(timer); };
  }, [current?.id, current?.genomeId, current?.token]);

  if (!current) return null;
  const view = genomeDownloadView(current.genomeId, current.kind, progress);
  const title = current.kind === 'genes' ? `${current.genomeId} genes` : `Loading ${current.genomeId}`;
  const onCancel = () => {
    setProgress(p => (p ? { ...p, state: 'cancelling' } : p));
    // The request's own token: its run, even before the first poll (audit 63 C-22); never a later run of the genome.
    cancelGenomeDownload(current.genomeId, undefined, current.token).catch(e => setCancelError(e instanceof Error ? e.message : 'Could not cancel'));
  };
  return (
    <div className="fixed bottom-3 left-3 z-[90] w-[20rem] max-w-[calc(100vw-1.5rem)] text-[12px] shadow-lg" data-testid="genome-download-card"
      data-genome={current.genomeId} data-kind={current.kind}>
      <JobStatus
        title={title}
        state={view.state}
        stage={view.stage}
        steps={genomeDownloadSteps(current.kind)}
        stepIndex={view.stepIndex}
        runKey={`${current.id}`}
        startedAt={current.startedAt}
        progress={view.progress}
        message={cancelError ?? view.message}
        onCancel={onCancel}
        note={current.kind === 'genes' ? 'Cancel keeps the loaded annotation.' : 'Cancel keeps the loaded reference.'}
        progressLabel={`${title} download progress`}
        testId="genome-download"
      />
    </div>
  );
}
