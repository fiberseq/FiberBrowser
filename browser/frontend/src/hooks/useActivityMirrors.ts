/**
 * Running states held by other stores, as activities (stores/activityStore.ts): a panel's read load, a refill pass,
 * the toolbar's peak scan, a consensus run, the Hub's scan and association jobs, the nucleosome Analyse, a dataset
 * being reopened. Mounted once (Browser, not in render mode). Each mirror claims the requests it stands for, so the
 * toolbar lists "Filling from all reads" once, not also as the request behind it.
 */
import { useEffect } from 'react';
import { useBrowserStore, type BrowserState } from '../stores/browserStore';
import { useLiveJobs } from '../stores/liveJobsStore';
import { syncActivity, type Activity, type ActivityProgress } from '../stores/activityStore';
import { READ_TRACK_ROUTES } from '../api/readOperations';
import { useHubJob } from '../features/hub/hubJob';
import { useAssocJob } from '../features/hub/assocJob';
import { useNucJob } from '../features/nucleosomes/nucJob';

type Mirror = Omit<Activity, 'id' | 'startedAt'>;

export const REFILL_PATHS = ['/api/assign_to_clusters'];
const LIVE = new Set(['queued', 'running', 'cancelling']);
/** A job whose state has not changed for this long is no longer followed: its panel stopped polling, or every poll
 * fails (a job the server no longer knows answers 404 forever). Live jobs change on every poll (about each second). */
export const JOB_STALE_MS = 15_000;

/** The panels' running states in the browser store, by activity id. Pure. */
export function browserMirrors(s: Pick<BrowserState, 'readTrackStatus' | 'clusterRefillRunning' | 'reopeningDatasets'>
  & Partial<Pick<BrowserState, 'fullViewPanelId' | 'panels'>>): Record<string, Mirror> {
  const out: Record<string, Mirror> = {};
  // Full view in place: the other panels are hidden and suspend their work (a load cut short there keeps its flag
  // until the panel is shown again and reloads). Only the shown panel's load is feedback.
  const shown = s.fullViewPanelId && s.panels?.some(p => p.id === s.fullViewPanelId)
    ? new Set(s.panels.filter(p => p.id === s.fullViewPanelId).map(p => p.stateKey ?? p.datasetId)) : null;
  for (const [key, status] of Object.entries(s.readTrackStatus ?? {})) {
    if (!status?.loading || (shown && !shown.has(key))) continue;
    const ds = status.datasetId;
    // This panel's own read requests (tagged by useReadTrackData; a combined request names every dataset it loads).
    // Another view's requests for the same dataset (Plots, Quantify) stay listed on their own.
    const mine = ds ? [`@readtrack#${ds}`] : READ_TRACK_ROUTES;
    // The reads held are the previous view's: a new view loads. Else the same view reloads (a read filter, a
    // cluster shown or hidden, a refresh). Shown only while its reads (or the steps before them) are requested: a
    // panel that was hidden mid-load can keep its flag with nothing running.
    // It claims only its own requests (the steps before and after them, a read set, the filter sync, the read
    // enrichment, stay listed on their own). Shown for as long as the panel says it loads.
    out[`reads:${key}`] = { label: status.stale ? 'Loading reads…' : 'Updating reads…', scope: [key], rank: 1, claims: mine };
  }
  for (const [key, run] of Object.entries(s.clusterRefillRunning ?? {})) {
    out[`refill:${key}`] = {
      label: 'Filling from all reads…', scope: [key], claims: REFILL_PATHS, rank: 3,
      ...(typeof run?.scanned === 'number' ? { progress: { done: run.scanned, ...(typeof run.total === 'number' ? { total: run.total } : {}), unit: 'reads' } } : {}),
    };
  }
  if (s.reopeningDatasets?.length) out.reopen = { label: `Reopening ${s.reopeningDatasets.join(', ')}…` };
  return out;
}

function jobProgress(p: { completed?: number | null; total?: number | null; unit?: string | null } | null | undefined): { progress?: ActivityProgress } {
  return p && typeof p.completed === 'number'
    ? { progress: { done: p.completed, ...(typeof p.total === 'number' ? { total: p.total } : {}), ...(p.unit ? { unit: p.unit } : {}) } }
    : {};
}

/** The toolbar's peak scan and the Footprints panel's consensus run (`fresh`: its state changed lately). Pure. */
export function liveJobMirrors(j: Pick<ReturnType<typeof useLiveJobs.getState>, 'scanning' | 'consensus'>, fresh = true): Record<string, Mirror> {
  const out: Record<string, Mirror> = {};
  if (j.scanning) out.scan = { label: 'Scanning peaks…', claims: ['/api/scan_peaks'] };
  const c = j.consensus;
  if (fresh && c && LIVE.has(c.status)) out.consensus = { label: 'Finding classes…', ...jobProgress(c.progress) };
  return out;
}

/** The Hub's scan and association jobs and the nucleosome Analyse (those `fresh` says still change). Pure. */
export function featureJobMirrors(jobs: {
  hub?: { status: string; progress?: { completed?: number; total?: number } | null } | null;
  assoc?: { status: string; progress?: { completed?: number; total?: number } | null } | null;
  nuc?: { status: string; progress?: { completed?: number; total?: number } | null } | null;
}, fresh: { hub?: boolean; assoc?: boolean; nuc?: boolean } = { hub: true, assoc: true, nuc: true }): Record<string, Mirror> {
  const out: Record<string, Mirror> = {};
  if (!fresh.hub) jobs = { ...jobs, hub: null };
  if (!fresh.assoc) jobs = { ...jobs, assoc: null };
  if (!fresh.nuc) jobs = { ...jobs, nuc: null };
  if (jobs.hub && LIVE.has(jobs.hub.status)) out.hub = { label: 'Scanning features…', claims: ['/api/scan/jobs'], ...jobProgress(jobs.hub.progress) };
  if (jobs.assoc && LIVE.has(jobs.assoc.status)) out.assoc = { label: 'Finding associations…', claims: ['/api/hub/assoc/jobs'], ...jobProgress(jobs.assoc.progress) };
  if (jobs.nuc && LIVE.has(jobs.nuc.status)) out.nuc = { label: 'Analysing nucleosomes…', claims: ['/api/nuc/jobs'], ...jobProgress(jobs.nuc.progress) };
  return out;
}

function syncGroup(prefix: string, mirrors: Record<string, Mirror>, ids: Set<string>): Set<string> {
  for (const id of ids) if (!(id in mirrors)) syncActivity(`${prefix}${id}`, null);
  for (const [id, m] of Object.entries(mirrors)) syncActivity(`${prefix}${id}`, m);
  return new Set(Object.keys(mirrors));
}

export function useActivityMirrors(): void {
  useEffect(() => {
    // A figure render shows no feedback: nothing to mirror.
    if (typeof window !== 'undefined' && (window as unknown as { __FIBERBROWSER_RENDER_MODE?: unknown }).__FIBERBROWSER_RENDER_MODE) return;
    let browserIds = new Set<string>();
    let jobIds = new Set<string>();
    let featureIds = new Set<string>();
    // When each followed job last changed (a poll answered).
    const seen: Record<string, { job: unknown; at: number }> = {};
    const fresh = (name: string, job: unknown) => {
      if (seen[name]?.job !== job) seen[name] = { job, at: Date.now() };
      return Date.now() - seen[name].at < JOB_STALE_MS;
    };
    const syncBrowser = (s: BrowserState) => { browserIds = syncGroup('m:', browserMirrors(s), browserIds); };
    const syncJobs = () => {
      const j = useLiveJobs.getState();
      jobIds = syncGroup('j:', liveJobMirrors(j, fresh('consensus', j.consensus)), jobIds);
    };
    const syncFeatures = () => {
      const hub = useHubJob.getState().job, assoc = useAssocJob.getState().job, nuc = useNucJob.getState().job;
      featureIds = syncGroup('x:', featureJobMirrors({ hub, assoc, nuc },
        { hub: fresh('hub', hub), assoc: fresh('assoc', assoc), nuc: fresh('nuc', nuc) }), featureIds);
    };
    syncBrowser(useBrowserStore.getState());
    syncJobs();
    syncFeatures();
    const offBrowser = useBrowserStore.subscribe((s, prev) => {
      if (s.readTrackStatus === prev.readTrackStatus && s.clusterRefillRunning === prev.clusterRefillRunning
        && s.reopeningDatasets === prev.reopeningDatasets && s.fullViewPanelId === prev.fullViewPanelId
        && s.panels === prev.panels) return;
      syncBrowser(s);
    });
    const offJobs = useLiveJobs.subscribe(syncJobs);
    const offs = [useHubJob.subscribe(syncFeatures), useAssocJob.subscribe(syncFeatures), useNucJob.subscribe(syncFeatures)];
    // A job that stops changing leaves the list.
    const staleCheck = setInterval(() => { syncJobs(); syncFeatures(); }, 5_000);
    return () => {
      offBrowser(); offJobs(); for (const off of offs) off(); clearInterval(staleCheck);
      for (const id of browserIds) syncActivity(`m:${id}`, null);
      for (const id of jobIds) syncActivity(`j:${id}`, null);
      for (const id of featureIds) syncActivity(`x:${id}`, null);
    };
  }, []);
}

/** A running state of a component (its own useState), as an activity while `active`. */
export function useActivityFlag(id: string, active: boolean, mirror: Mirror): void {
  const key = JSON.stringify(mirror);
  useEffect(() => {
    syncActivity(`f:${id}`, active ? mirror : null);
  }, [id, active, key]);  // eslint-disable-line react-hooks/exhaustive-deps -- mirror by content
  useEffect(() => () => syncActivity(`f:${id}`, null), [id]);
}
