/**
 * What a finished Find classes run does to the browser, kept outside the Footprints body so it happens even when that
 * body is gone by then: the datasets take the run's layers (derived_layers: the class track appears), the run's
 * primary class layer is switched on, and the class view loads the run.
 *
 * 3.2: the body is the hub's Find › Footprint classes tab, and closing the hub (Esc, H) unmounts it. A run that
 * finished after that used to leave the reads without its class track (its completion was only handled by the
 * mounted body's poll). `watchConsensusJob` keeps polling a running job until it finishes, whatever is mounted;
 * `applyConsensusCompletion` is idempotent per job id, so the body and the watcher can both call it. The watcher stays
 * registered until the completion is applied; a dataset refresh that does not come back is tried once more, then a
 * plain one-line notice above the reads says how to add the class track (the Find tab applies it when opened).
 */
import { getConsensusJob, type ConsensusJob } from '../../../api/consensusWorkflow';
import { getDatasets } from '../../../api/datasets';
import { useBrowserStore } from '../../../stores/browserStore';
import { useConsensusViewStore } from '../../../stores/consensusViewStore';
import { useReferenceNoticeStore } from '../../../stores/referenceNoticeStore';

/** Shown when the finished run's class track could not be added to the reads after a retry. */
export const CONSENSUS_COMPLETION_NOTICE = 'A Find classes run finished, but its class track was not added to the reads yet. Close and reopen Find › Footprint classes to add it.';

const applied = new Set<string>();
const inflight = new Map<string, Promise<boolean>>();
const watching = new Map<string, () => void>();
const LIVE = new Set(['queued', 'running', 'cancelling']);

async function applyNow(job: Pick<ConsensusJob, 'job_id' | 'status' | 'layers'>, fetchDatasets: typeof getDatasets, retryMs: number): Promise<boolean> {
  void useConsensusViewStore.getState().load(job.job_id);
  let response: Awaited<ReturnType<typeof getDatasets>>;
  try { response = await fetchDatasets(); }
  catch {
    // One more try after a pause; then a plain notice above the reads (the next caller tries again).
    await new Promise(r => setTimeout(r, retryMs));
    try { response = await fetchDatasets(); }
    catch (e) { useReferenceNoticeStore.getState().setNotice(CONSENSUS_COMPLETION_NOTICE); throw e; }
  }
  const store = useBrowserStore.getState();
  store.setDatasets(store.datasets.map(d => {
    const server = response.datasets.find(v => v.id === d.id);
    return server ? { ...d, available_layers: server.available_layers, derived_layers: server.derived_layers } : d;
  }));
  // A completed run opens as one clear, consolidated result. Intermediate, XCR and manual layers remain available in
  // Display filters. Recaller runs show the recaller's own calls (what it counted); other engines their native calls.
  const primary = (job.layers ?? []).includes('tf_rc') ? 'tf_rc' : 'tf_cr';
  for (const name of job.layers ?? []) store.toggleModType(name, name === primary);
  store.triggerRefresh();
  const notices = useReferenceNoticeStore.getState();
  if (notices.notice === CONSENSUS_COMPLETION_NOTICE) notices.setNotice(null);
  return true;
}

/**
 * Apply a completed run once (later calls for the same job do nothing). Returns whether this call applied it. A
 * dataset refresh that does not come back is tried once more; if that also does not, a plain notice says how to add the
 * class track, the promise rejects and the next caller tries again. A call while another is applying the same job
 * shares its outcome (resolves false when it applied, rejects when it did not).
 */
export async function applyConsensusCompletion(job: Pick<ConsensusJob, 'job_id' | 'status' | 'layers'>,
  fetchDatasets: typeof getDatasets = getDatasets, o: { retryMs?: number } = {}): Promise<boolean> {
  if (job.status !== 'complete' || applied.has(job.job_id)) return false;
  const running = inflight.get(job.job_id);
  if (running) return running.then(() => false);
  const p = applyNow(job, fetchDatasets, o.retryMs ?? 1500);
  inflight.set(job.job_id, p);
  try { await p; applied.add(job.job_id); return true; }
  finally { inflight.delete(job.job_id); }
}

/**
 * Poll a running job until it leaves the running states, then apply it (once). A job already watched is not watched
 * twice. Returns a function that stops watching (tests; nothing in the app needs to stop it).
 */
export function watchConsensusJob(jobId: string, o: { intervalMs?: number; retryMs?: number; fetchJob?: (id: string) => Promise<ConsensusJob>; fetchDatasets?: typeof getDatasets } = {}): () => void {
  const existing = watching.get(jobId);
  if (existing) return existing;
  if (applied.has(jobId)) return () => undefined;
  let alive = true;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const stop = () => { alive = false; if (timer) clearTimeout(timer); watching.delete(jobId); };
  const poll = async () => {
    if (!alive) return;
    try {
      const job = await (o.fetchJob ?? getConsensusJob)(jobId);
      if (!alive) return;
      if (!LIVE.has(job.status)) {
        // Apply (a retry and the notice are inside), then stop watching.
        if (job.status === 'complete') await applyConsensusCompletion(job, o.fetchDatasets, { retryMs: o.retryMs ?? o.intervalMs }).catch(() => undefined);
        stop();
        return;
      }
    } catch { /* a missed poll: try again */ }
    if (alive) timer = setTimeout(() => { void poll(); }, o.intervalMs ?? 1500);
  };
  watching.set(jobId, stop);
  timer = setTimeout(() => { void poll(); }, o.intervalMs ?? 1500);
  return stop;
}

/** For tests: forget every applied and watched job. */
export function resetConsensusCompletionForTests(): void {
  for (const stop of [...watching.values()]) stop();
  applied.clear();
  inflight.clear();
}
