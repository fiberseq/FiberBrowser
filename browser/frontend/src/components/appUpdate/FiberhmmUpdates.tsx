import { useEffect, useState } from 'react';
import { getAppInfo, type FiberhmmSelection, type FiberhmmUpdateJob } from '../../api/appUpdate';
import { useAppUpdateStore } from './appUpdateStore';
import { useFiberhmmUpdateStore } from './fiberhmmUpdateStore';
import { JobStatus } from '../controls/shared/JobStatus';
import { formatTransfer } from '../../utils/genomeDownloadProgress';

/** The install's wheel download (bytes of the total when the server says it), then its checks, with Cancel until it
 *  is activated. */
function FiberhmmInstallProgress({ job, onCancel }: { job: FiberhmmUpdateJob; onCancel: () => void }) {
  const received = job.received ?? 0;
  const total = job.total ?? null;
  const downloading = job.stage !== 'checking';
  const known = downloading && total != null && total > 0 && received <= total;
  const stage = job.cancelling ? 'Cancelling…' : downloading ? `Downloading FiberHMM${job.version ? ` ${job.version}` : ''}` : 'Checking compatibility…';
  return (
    <JobStatus
      title="FiberHMM update"
      state={job.cancelling ? 'cancelling' : 'running'}
      stage={stage}
      progress={known ? { fraction: received / total!, completed: Math.round(received / 1e5) / 10, total: Math.round(total! / 1e5) / 10, unit: 'MB' } : null}
      message={downloading && received > 0 && !known ? `${formatTransfer(received)} received` : null}
      onCancel={job.activating ? undefined : onCancel}
      testId="fiberhmm-install"
    />
  );
}

/** Shared by Settings and the software update dialog. Quiet check failures stay silent. */
export function FiberhmmUpdates({ selection }: { selection?: FiberhmmSelection }) {
  const check = useAppUpdateStore(s => s.check?.fiberhmm);
  const { job, error, restartBusy, load, install, cancelInstall, revert, restart } = useFiberhmmUpdateStore();
  const [latestSelection, setLatestSelection] = useState<FiberhmmSelection>();
  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    let alive = true;
    if (!selection || job.state === 'ready') {
      void getAppInfo().then(info => { if (alive) setLatestSelection(info.fiberhmm); }).catch(() => {});
    }
    return () => { alive = false; };
  }, [selection, job.state, job.version, job.message]);
  const fh = latestSelection ?? selection;
  const overridden = check?.blocked || fh?.requested.source === 'env' || fh?.app_choice?.source === 'custom';
  const active = fh?.source === 'updated';
  const pending = fh?.app_choice?.source === 'updated';
  const pipCommand = check?.pip_command ?? fh?.pip_command;
  const busy = job.state === 'installing' || restartBusy || job.state === 'restarting';
  return (
    <div className="space-y-1 rounded border border-gray-200 px-2 py-2 text-[12px] dark:border-white/10" data-testid="fiberhmm-updates">
      {fh && <p>FiberHMM in use: {active ? `updated ${fh.version}` : `${fh.bundled.kind === 'bundled' && fh.source === 'bundled' ? 'bundled ' : ''}${fh.running?.version ?? fh.version ?? '?'}`}</p>}
      {!selection && fh?.notices.map(notice => <p key={notice} role="status">{notice}</p>)}
      {check?.status === 'update_available' && <>
        <p>FiberHMM {check.latest} is available (in use: {check.current ?? '?'}).</p>
        {check.reverted && <p>You went back to the bundled FiberHMM from {check.latest}.</p>}
        {check.packaged ? (
          overridden ? <p>FIBERHMM_SOURCE_DIR or Custom path takes precedence. Select bundled FiberHMM to use updates.</p> :
          <button type="button" className="fb-btn-primary px-2 py-1" disabled={busy || job.state === 'ready'} onClick={() => void install()}>Update FiberHMM to {check.latest}</button>
        ) : <code className="block select-all">{check.pip_command}</code>}
      </>}
      {check?.needs_app_update && <p data-testid="fiberhmm-needs-app">FiberHMM {check.needs_app_update.version} needs a newer FiberBrowser app.</p>}
      {!fh?.packaged && pipCommand && check?.status !== 'update_available' && <code className="block select-all">{pipCommand}</code>}
      {(active || pending) && !overridden && <button type="button" className="fb-btn-secondary px-2 py-1" disabled={busy} onClick={() => void revert()}>Use bundled FiberHMM</button>}
      {job.state === 'installing' && <FiberhmmInstallProgress job={job} onCancel={() => void cancelInstall()} />}
      {job.message && <p role={job.state === 'needs_app_update' || job.state === 'error' ? 'alert' : 'status'}>{job.message}</p>}
      {(job.state === 'ready' || job.state === 'restarting' || fh?.app_choice?.restart_needed) && !overridden &&
        <button type="button" className="fb-btn-primary px-2 py-1" disabled={restartBusy} onClick={() => void restart()}>{restartBusy ? 'Saving session and restarting…' : 'Restart FiberBrowser'}</button>}
      {error && <p role="alert">{error}</p>}
    </div>
  );
}
