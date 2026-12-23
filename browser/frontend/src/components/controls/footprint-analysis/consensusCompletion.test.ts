/**
 * A Find classes run that finishes after its body closed (3.2: Esc closes the hub with the Find › Footprint classes tab
 * in it) still gives the reads its class track: the watcher polls the job and applies it once.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import { useReferenceNoticeStore } from '../../../stores/referenceNoticeStore';
import { applyConsensusCompletion, CONSENSUS_COMPLETION_NOTICE, resetConsensusCompletionForTests, watchConsensusJob } from './consensusCompletion';
import { consensusJobId } from '../../tracks/ConsensusFamilyTrack';

afterEach(() => { resetConsensusCompletionForTests(); vi.useRealTimers(); useReferenceNoticeStore.getState().setNotice(null); });

const ds = (derived: Record<string, unknown> = {}) => ({ id: 'ds1', label: 'ds1', available_layers: {}, derived_layers: derived });
const server = { datasets: [ds({ tf_rc: { id: 'tf_rc', consensus_job_id: 'j1' } })] };

describe('consensus completion outside the Footprints body', () => {
  it('the watcher applies a run that finishes after the body is gone: the class track has its job; once only', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({ datasets: [ds()] } as never);
    const statuses = ['running', 'running', 'complete'];
    const fetchJob = vi.fn(async (id: string) => ({ job_id: id, status: statuses.shift() ?? 'complete', layers: ['tf_rc', 'tf_cr'] }) as never);
    const fetchDatasets = vi.fn(async () => server as never);
    watchConsensusJob('j1', { intervalMs: 10, fetchJob, fetchDatasets });
    watchConsensusJob('j1', { intervalMs: 10, fetchJob, fetchDatasets });   // watched once
    expect(consensusJobId(useBrowserStore.getState().datasets[0])).toBeNull();
    for (let i = 0; i < 6; i++) await vi.advanceTimersByTimeAsync(10);
    expect(fetchJob).toHaveBeenCalledTimes(3);
    expect(fetchDatasets).toHaveBeenCalledTimes(1);
    expect(consensusJobId(useBrowserStore.getState().datasets[0])).toBe('j1');
    // The body's own completion (mounted again) does not apply it a second time.
    expect(await applyConsensusCompletion({ job_id: 'j1', status: 'complete', layers: ['tf_rc'] }, fetchDatasets)).toBe(false);
    expect(fetchDatasets).toHaveBeenCalledTimes(1);
  });

  it('a cancelled or failed run is not applied; a failed dataset read lets the next caller try again', async () => {
    vi.useFakeTimers();
    const fetchDatasets = vi.fn(async () => server as never);
    watchConsensusJob('j2', { intervalMs: 10, fetchJob: async id => ({ job_id: id, status: 'cancelled' }) as never, fetchDatasets });
    await vi.advanceTimersByTimeAsync(30);
    expect(fetchDatasets).not.toHaveBeenCalled();
    vi.useRealTimers();
    const failing = vi.fn().mockRejectedValueOnce(new Error('boom')).mockRejectedValueOnce(new Error('boom')).mockResolvedValue(server);
    await expect(applyConsensusCompletion({ job_id: 'j3', status: 'complete', layers: [] }, failing, { retryMs: 0 })).rejects.toThrow('boom');
    expect(failing).toHaveBeenCalledTimes(2);   // tried once more before giving up
    expect(await applyConsensusCompletion({ job_id: 'j3', status: 'complete', layers: [] }, failing, { retryMs: 0 })).toBe(true);
  });

  it('the watcher applies the completion before it stops: a watch call during the apply joins it', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({ datasets: [ds()] } as never);
    let release: (v: unknown) => void = () => undefined;
    const fetchDatasets = vi.fn(() => new Promise(r => { release = r; }) as never);
    const fetchJob = vi.fn(async (id: string) => ({ job_id: id, status: 'complete', layers: ['tf_rc'] }) as never);
    const stop = watchConsensusJob('j4', { intervalMs: 10, fetchJob, fetchDatasets });
    await vi.advanceTimersByTimeAsync(10);
    expect(fetchDatasets).toHaveBeenCalledTimes(1);
    expect(watchConsensusJob('j4', { intervalMs: 10, fetchJob, fetchDatasets })).toBe(stop);   // still watched while applying
    release(server);
    await vi.advanceTimersByTimeAsync(10);
    expect(consensusJobId(useBrowserStore.getState().datasets[0])).toBe('j1');
    expect(watchConsensusJob('j4', { intervalMs: 10, fetchJob, fetchDatasets })).not.toBe(stop);   // done: stopped
  });

  it('a failed dataset refresh is retried once; it then succeeds with no message', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({ datasets: [ds()] } as never);
    const fetchDatasets = vi.fn().mockRejectedValueOnce(new Error('boom')).mockResolvedValue(server);
    watchConsensusJob('j5', { intervalMs: 10, fetchJob: async id => ({ job_id: id, status: 'complete', layers: ['tf_rc'] }) as never, fetchDatasets });
    for (let i = 0; i < 4; i++) await vi.advanceTimersByTimeAsync(10);
    expect(fetchDatasets).toHaveBeenCalledTimes(2);
    expect(consensusJobId(useBrowserStore.getState().datasets[0])).toBe('j1');
    expect(useReferenceNoticeStore.getState().notice).toBeNull();
  });

  it('a refresh that fails twice shows a plain message (no error wording) and lets the Find tab apply it later', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({ datasets: [ds()] } as never);
    const fetchDatasets = vi.fn().mockRejectedValue(new Error('boom'));
    watchConsensusJob('j6', { intervalMs: 10, fetchJob: async id => ({ job_id: id, status: 'complete', layers: ['tf_rc'] }) as never, fetchDatasets });
    for (let i = 0; i < 6; i++) await vi.advanceTimersByTimeAsync(10);
    expect(fetchDatasets).toHaveBeenCalledTimes(2);
    const notice = useReferenceNoticeStore.getState().notice;
    expect(notice).toMatch(/Find classes run finished/);
    expect(notice).not.toMatch(/error|fail|boom/i);
    expect(await applyConsensusCompletion({ job_id: 'j6', status: 'complete', layers: ['tf_rc'] }, async () => server as never)).toBe(true);
    expect(useReferenceNoticeStore.getState().notice).toBeNull();   // a later successful apply clears it
  });

  it('a watcher that meets the body’s apply in flight waits for its outcome: a failed one shows the notice, not silence', async () => {
    vi.useFakeTimers();
    useBrowserStore.setState({ datasets: [ds()] } as never);
    const failing = vi.fn().mockRejectedValue(new Error('boom'));
    const body = applyConsensusCompletion({ job_id: 'j7', status: 'complete', layers: ['tf_rc'] }, failing, { retryMs: 50 }).catch(() => 'gave up');
    watchConsensusJob('j7', { intervalMs: 10, fetchJob: async id => ({ job_id: id, status: 'complete', layers: ['tf_rc'] }) as never, fetchDatasets: failing });
    await vi.advanceTimersByTimeAsync(10);
    const again = watchConsensusJob('j7', { intervalMs: 10, fetchDatasets: failing });
    expect(watchConsensusJob('j7', {})).toBe(again);   // still watched while the body's apply runs
    await vi.advanceTimersByTimeAsync(60);
    expect(await body).toBe('gave up');
    expect(failing).toHaveBeenCalledTimes(2);   // one apply (with its retry), shared
    expect(useReferenceNoticeStore.getState().notice).toBe(CONSENSUS_COMPLETION_NOTICE);
  });
});

