/**
 * An insertion's inserted bases (fb-n9-sv), fetched on demand by read id and
 * query interval (GET /api/sv/insert_seq), never carried in every read
 * payload. Cached per dataset/read/interval for the hover and the copy.
 */
import { useEffect, useState } from 'react';
import { fetchJson } from '../api/sharedFetch';
import { copyText } from './clipboard';
import { useReadActionsStore } from '../stores/readActionsStore';
import { useBrowserStore } from '../stores/browserStore';
import { readPolicyParams } from './readPolicyParams';
import { readPolicyKeyOf } from './readPolicyKey';
import { useWorkspaceSettingsKey, workspaceSettingsKeyNow } from '../features/variants/workspaceSettingsKey';

export interface InsertionRef {
  datasetId: string;
  chrom: string;
  readId: string;
  analysisId?: string;
  sourceIdentity?: string;
  event: { ref: number; raw_ref?: number; q: number; len: number; seq?: string };
  sourcePath?: string;
  recordSha256?: string;
  view?: [number, number] | null;
}

const cache = new Map<string, Promise<string>>();
const MAX_CACHED = 200;

function datasetSourceIdentity(datasetId: string): string {
  const ds = useBrowserStore.getState().datasets.find(d => d.id === datasetId);
  if (!ds) return '';
  return JSON.stringify(ds.source_identity ?? ds.paths ?? ds.path ?? '');
}

function keyOf(r: InsertionRef): string {
  const st = useBrowserStore.getState();
  const srcId = r.sourceIdentity ?? datasetSourceIdentity(r.datasetId);
  return [
    r.datasetId, srcId, r.chrom, r.readId, r.analysisId ?? '', r.event.raw_ref ?? r.event.ref, r.event.q, r.event.len,
    r.sourcePath ?? '', r.recordSha256 ?? '', r.view ? `${r.view[0]}-${r.view[1]}` : '',
    String(Boolean(st.showDuplicateReads)), String(Boolean(st.showQcFailReads)),
    readPolicyKeyOf(st), workspaceSettingsKeyNow(),
  ].join('|');
}

export function clearInsertedSequenceCache(): void {
  cache.clear();
}

export function fetchInsertedSequence(r: InsertionRef): Promise<string> {
  // An event from a FiberHMM sv bigBed has no read sequence (q -1): the bases need the BAM.
  if (r.event.q < 0) return Promise.reject(new Error('The SV layer has no read sequence: open the BAM for the inserted bases.'));
  const key = keyOf(r);
  const have = cache.get(key);
  if (have) return have;
  const st = useBrowserStore.getState();
  const params = new URLSearchParams({
    dataset_id: r.datasetId, chrom: r.chrom, ref: String(r.event.raw_ref ?? r.event.ref), read_id: r.readId,
    q: String(r.event.q), len: String(r.event.len),
    ...(r.analysisId ? { analysis_id: r.analysisId } : {}),
    include_duplicates: String(Boolean(st.showDuplicateReads)),
    include_qcfail: String(Boolean(st.showQcFailReads)),
    ...(r.sourcePath ? { source_path: r.sourcePath } : {}),
    ...(r.recordSha256 ? { record_sha256: r.recordSha256 } : {}),
    ...(r.view && r.view[1] > r.view[0] ? { view_start: String(Math.floor(r.view[0])), view_end: String(Math.ceil(r.view[1])) } : {}),
  });
  const promise = fetchJson<{ seq: string }>(`/api/sv/insert_seq?${readPolicyParams(params)}`).then(out => out.seq);
  promise.catch(() => cache.delete(key));
  if (cache.size >= MAX_CACHED) cache.delete(cache.keys().next().value as string);
  cache.set(key, promise);
  return promise;
}

/** Copy an insertion's full inserted sequence, saying so on the panel. */
export async function copyInsertedSequence(r: InsertionRef & { stateKey: string }): Promise<boolean> {
  const notice = useReadActionsStore.getState().showNotice;
  try {
    const seq = await fetchInsertedSequence(r);
    const ok = await copyText(seq);
    notice(r.stateKey, ok ? `Inserted sequence copied (${seq.length.toLocaleString()} bp)` : 'Could not copy');
    return ok;
  } catch {
    notice(r.stateKey, 'Could not load the inserted sequence');
    return false;
  }
}

/** The first `n` inserted bases for a hover (null while loading or on failure). */
export function useInsertedBases(r: InsertionRef | null, n = 30): string | null {
  const [bases, setBases] = useState<string | null>(null);
  const storeSourceIdentity = useBrowserStore(s => {
    if (!r) return '';
    const ds = s.datasets.find(d => d.id === r.datasetId);
    return ds ? JSON.stringify(ds.source_identity ?? ds.paths ?? ds.path ?? '') : '';
  });
  const policyKey = useBrowserStore(readPolicyKeyOf);
  const workspaceKey = useWorkspaceSettingsKey();
  void policyKey; void workspaceKey;
  const key = r ? keyOf({ ...r, sourceIdentity: r.sourceIdentity ?? storeSourceIdentity }) : '';
  useEffect(() => {
    setBases(null);
    if (!r) return;
    if (r.event.seq) {
      setBases(r.event.seq.slice(0, n));
      return;
    }
    let live = true;
    // A short pause so a pointer sweeping across reads fetches nothing.
    const timer = window.setTimeout(() => {
      fetchInsertedSequence(r).then(seq => { if (live) setBases(seq.slice(0, n)); }).catch(() => { if (live) setBases(null); });
    }, 150);
    return () => { live = false; window.clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, n]);
  return bases;
}
