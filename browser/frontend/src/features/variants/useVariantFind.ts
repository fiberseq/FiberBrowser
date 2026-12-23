/**
 * Find's data (3.2.1 V3): `POST /api/variants/find` for the pooled datasets in the view, and the SNP scans of every
 * aligned dataset in the pool (the merge reads cached scans only, so Scan / Auto scan each one; the selected
 * dataset's own scan stays useSnpScan's, for the SNP channel and Genotype).
 *
 * The request is debounced and the previous one cancelled; the rows of the previous view stay shown, marked stale,
 * until the new ones arrive (as the 3.2.0 SVs tab did).
 */
import { strandsByDataset } from './scanTarget';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { fetchJson } from '../../api/sharedFetch';
import { scanSnps, type ScanTarget, type SnpParams } from './api';
import { MAX_SCAN_SPAN } from './useSnpScan';
import { useVariantsStore } from './variantsState';
import type { EvidencePolicy, FindResponse } from './variantIdentity';
import type { PoolDataset } from './findModel';
import { useBrowserStore } from '../../stores/browserStore';
import { scanPopulationKey, snpCapable } from './useSnpScan';

import type { SvConflictOptions } from '../../utils/svConflicts';

export const FIND_DEBOUNCE_MS = 350;

export interface FindRegion { chrom: string; start: number; end: number }

export interface FindRequest {
  region: FindRegion | null;
  datasets: string[];
  policy: EvidencePolicy;
  minLen: number;
  params: SnpParams;
  duplicates: boolean;
  qcfail: boolean;
  /** Also the SNP calls that fail a filter (Show failing). */
  failing: boolean;
  /** The SV clip-conflict options (View › SVs: Advanced); sent beside the policy, as the SV row and the lens send them. */
  conflictOptions?: SvConflictOptions;
  /** The selected panel's own reference (a panel on another assembly): the pool's datasets are on it. */
  genome?: string | null;
  /** Each pooled dataset's displayed reads where its panel shows a subset ([] an empty one): Find's rows and the scans
   *  it reads are that subset's (Codex audit 63 G4 #5). */
  readIds?: Record<string, string[]>;
  /** Each pooled dataset's reads hidden with Hide read: never counted or listed (Codex audit 63 G5 #1). */
  hiddenReads?: Record<string, string[]>;
  /** With Spanning reads only, each pooled dataset's own panel view (datasetPanelView): its counts judge Spanning
   *  there, never on the selected dataset's (merge audit 63 Codex 321 r3 #11); null: not displayed here. */
  views?: Record<string, [number, number] | null>;
  /** Anything else the rows depend on (the read filters, the uncalled-read rule): a change asks again. */
  identity?: string;
}

export function findBody(q: FindRequest): Record<string, unknown> | null {
  if (!q.region || !q.datasets.length) return null;
  return {
    chrom: q.region.chrom, start: Math.floor(q.region.start), end: Math.ceil(q.region.end), datasets: q.datasets, policy: q.policy,
    min_len: q.minLen, snp_params: { ...q.params, include_duplicates: q.duplicates, include_qcfail: q.qcfail }, snp_failing: q.failing,
    ...(q.conflictOptions ? { conflict_options: q.conflictOptions } : {}),
    ...(q.readIds && Object.keys(q.readIds).length ? { read_ids: q.readIds } : {}),
    ...(q.hiddenReads && Object.keys(q.hiddenReads).length ? { hidden_reads: q.hiddenReads } : {}),
    ...(q.views && Object.keys(q.views).length ? { views: q.views } : {}),
    // Each pooled dataset's DAF strand when its panel shows one (its scans are that strand's; 3.1.4 merge Codex #5).
    ...(() => { const st = strandsByDataset(useBrowserStore.getState(), q.datasets); return Object.keys(st).length ? { strands: st } : {}; })(),
  };
}

/** `genome`: a panel's own reference, as the SNP / SV requests name it (`panel_genome`, api.ts scopedUrl). */
export function postFind(body: Record<string, unknown>, signal?: AbortSignal, genome?: string | null): Promise<FindResponse> {
  const url = genome ? `/api/variants/find?panel_genome=${encodeURIComponent(genome)}` : '/api/variants/find';
  return fetchJson<FindResponse>(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal });
}

export interface FindState {
  data: FindResponse | null;
  /** The rows shown are of an earlier request (a new one is on its way). */
  stale: boolean;
  loading: boolean;
  error: string | null;
  refresh: () => void;
}

/** `ready`: the view's reads have arrived (the reads load first; background work waits for them, as the lens's list). */
export function useVariantFind(q: FindRequest, scanRevision: string, ready = true): FindState {
  const body = useMemo(() => findBody(q), [q]);
  const key = body ? JSON.stringify([body, q.identity ?? '', scanRevision, q.genome ?? null]) : '';
  const [nonce, setNonce] = useState(0);
  // `key`: the request the rows are of; `errorKey`: the request that failed (a failed refresh keeps the earlier rows,
  // still marked stale: they are not of the request asked).
  const [state, setState] = useState<{ key: string; data: FindResponse | null; error: string | null; errorKey?: string }>({ key: '', data: null, error: null });
  const [loading, setLoading] = useState(false);
  useEffect(() => {
    if (!body) { setState({ key: '', data: null, error: null }); return; }
    if (!ready) return;
    const ctrl = new AbortController();
    setLoading(true);
    const timer = window.setTimeout(() => {
      postFind(body, ctrl.signal, q.genome)
        .then(data => { if (!ctrl.signal.aborted) { setState({ key, data, error: null }); setLoading(false); } })
        .catch(err => {
          if (ctrl.signal.aborted || (err as { name?: string })?.name === 'AbortError') return;
          setState(s => ({ key: s.key, data: s.data, errorKey: key, error: String((err as Error)?.message ?? err).replace(/^API error \d+: /, '') }));
          setLoading(false);
        });
    }, FIND_DEBOUNCE_MS);
    return () => { window.clearTimeout(timer); ctrl.abort(); };
    // (key is the request.)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, nonce, ready]);
  const refresh = useCallback(() => setNonce(n => n + 1), []);
  return { data: state.data, stale: Boolean(state.data) && state.key !== key, loading, error: state.errorKey === key ? state.error : null, refresh };
}

// ── The pool's SNP scans ────────────────────────────────────────────────────

/** Scans asked for on this page (client key → the scan key it returned), so a view is scanned once per dataset and
 *  setting; a repeat restores that scan as the dataset's latest (Codex audit 63 D-18), or scans again when the store
 *  no longer holds it. Bounded with the scan store. */
const poolScanned = new Map<string, string>();
const POOL_SCANNED_MAX = 64;

export function poolScanKey(datasetId: string, region: FindRegion, params: SnpParams, duplicates: boolean, qcfail: boolean, identity = ''): string {
  return JSON.stringify([datasetId, region.chrom, Math.floor(region.start), Math.ceil(region.end), params, duplicates, qcfail, identity]);
}

/** For tests and Clear: forget which pool scans ran. */
export function clearPoolScans(datasetId?: string): void {
  if (!datasetId) { poolScanned.clear(); return; }
  for (const k of [...poolScanned.keys()]) if ((JSON.parse(k) as unknown[])[0] === datasetId) poolScanned.delete(k);
}

/** This client key's scan: 'restored' (made its dataset's latest again), 'kept' (already the latest) or false (the
 *  store let it go: to be scanned). */
export function restorePoolScan(clientKey: string): 'restored' | 'kept' | false {
  const sk = poolScanned.get(clientKey);
  const scan = sk ? useVariantsStore.getState().scans[sk] : undefined;
  if (!scan) { poolScanned.delete(clientKey); return false; }
  const st = useVariantsStore.getState();
  if (st.latest[scan.dataset_id] === sk) return 'kept';
  st.putScan(scan);
  return 'restored';
}

export function rememberPoolScan(clientKey: string, scanKey: string): void {
  poolScanned.delete(clientKey);
  poolScanned.set(clientKey, scanKey);
  while (poolScanned.size > POOL_SCANNED_MAX) poolScanned.delete(poolScanned.keys().next().value as string);
}

export interface PoolScanState {
  scanning: boolean;
  /** Changes when a scan of the pool finishes (Find asks again). */
  revision: number;
  error: string | null;
  scanAll: () => void;
  /** Scan these datasets again (Find found no scan of them: the server let it go). */
  rescan: (ids: string[], onStart?: (id: string) => void) => void;
  cancel: () => void;
}

/**
 * The SNP scans of the pool's aligned datasets other than `primary` (useSnpScan scans that one, on its panel's own
 * reads): on Scan, and with Auto while Find shows SNPs. One at a time; a new view or setting cancels them.
 */
export function usePoolSnpScans({ pool, primary, region, params, duplicates, qcfail, identity, auto, active, ready = true, genome = null, readIds = {} }: {
  pool: PoolDataset[]; primary: string; region: FindRegion | null; params: SnpParams; duplicates: boolean; qcfail: boolean; identity: string;
  auto: boolean; active: boolean; ready?: boolean;
  /** The pool's reference when it is a panel's own (the scans ask on it, panel_genome). */
  genome?: string | null;
  /** Each dataset's displayed reads (FindRequest.readIds): its scan reads that subset (G4 #5). */
  readIds?: Record<string, string[]>;
}): PoolScanState {
  // (SNP-capable datasets only: a BAM, or a bigBed with a var layer; an SV-only bigBed has no SNP scan, never a
  // failure: G8 #12)
  const capable = useBrowserStore(st => JSON.stringify(pool.filter(d => d.kind === 'native' && snpCapable(st.datasets.find(x => x.id === d.id)))
    .map(d => d.id)));
  const others = useMemo(() => (JSON.parse(capable) as string[]).filter(id => id !== primary), [capable, primary]);
  const natives = useMemo(() => JSON.parse(capable) as string[], [capable]);
  const readIdsKey = JSON.stringify(readIds);
  const scanIdentity = `${genome ? `${identity}|genome:${genome}` : identity}|reads:${readIdsKey}`;
  const key = region ? JSON.stringify([others, region.chrom, Math.floor(region.start), Math.ceil(region.end), params, duplicates, qcfail, scanIdentity]) : '';
  const [scanning, setScanning] = useState(false);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const ctrl = useRef<AbortController | null>(null);

  const run = useCallback(async (force: boolean | string[], onStart?: (id: string) => void) => {
    if (!region || !(others.length || (Array.isArray(force) && force.length)) || region.end - region.start > MAX_SCAN_SPAN) return;
    const again = Array.isArray(force) ? new Set(force) : null;
    let restored = 0;
    // (a forced rescan may name the primary: its panel's own result can outlive the server's copy, G4 #12)
    const named = again ? natives.filter(id => again.has(id) && !others.includes(id)) : [];
    // (a named retry scans exactly the named datasets: never another uncached one that failed before, G6 #14)
    const todo = (again ? [...others, ...named].filter(id => again.has(id)) : others).filter(id => {
      if (force === true || again?.has(id)) return true;
      const ok = restorePoolScan(poolScanKey(id, region, params, duplicates, qcfail, scanIdentity));
      if (ok === 'restored') restored++;
      return !ok;
    });
    if (restored) setRevision(n => n + 1);
    if (!todo.length) return;
    ctrl.current?.abort();
    const c = new AbortController();
    ctrl.current = c;
    setScanning(true);
    setError(null);
    const failed: string[] = [];
    try {
      for (const id of todo) {
        const target: ScanTarget = { datasetId: id, chrom: region.chrom, start: Math.floor(region.start), end: Math.ceil(region.end), ...(genome ? { genome } : {}),
          ...(readIds[id] ? { readIds: readIds[id] } : {}) };
        // (a dataset's attempt is counted when its scan starts: a failure before it never spends its allowance, G5 #16)
        onStart?.(id);
        // (one dataset's failure never stops the others: each is scanned, the failures said after; G7 #17)
        try {
          const population = scanPopulationKey(useBrowserStore.getState(), id);   // (as asked: Codex 321 r1 #7)
          const scan = await scanSnps(target, params, duplicates, c.signal);
          if (c.signal.aborted) return;
          rememberPoolScan(poolScanKey(id, region, params, duplicates, qcfail, scanIdentity), scan.scan_key);
          // (Its SNP channel above the reads draws it; the hub lists it under Sets.)
          useVariantsStore.getState().putScan({ ...scan, target, population });
          setRevision(n => n + 1);
        } catch (err) {
          if (c.signal.aborted || (err as { name?: string })?.name === 'AbortError') return;
          failed.push(`${pool.find(d => d.id === id)?.label ?? id}: ${String((err as Error)?.message ?? err).replace(/^API error \d+: /, '')}`);
        }
      }
      if (failed.length) setError(failed.join(' · '));
    } catch (err) {
      if (!c.signal.aborted && (err as { name?: string })?.name !== 'AbortError') setError(String((err as Error)?.message ?? err).replace(/^API error \d+: /, ''));
    } finally {
      if (ctrl.current === c) { ctrl.current = null; setScanning(false); }
    }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [region, others, natives, params, duplicates, qcfail, scanIdentity, genome, readIdsKey]);

  useEffect(() => {
    if (!active || !auto || !key || !ready) return;
    const timer = window.setTimeout(() => { void run(false); }, 500);
    return () => window.clearTimeout(timer);
  }, [active, auto, key, run, ready]);
  // A new view or setting cancels the scans running.
  useEffect(() => () => { ctrl.current?.abort(); }, [key]);

  const scanAll = useCallback(() => { void run(true); }, [run]);
  const rescan = useCallback((ids: string[], onStart?: (id: string) => void) => { if (ids.length) void run(ids, onStart); }, [run]);
  const cancel = useCallback(() => { ctrl.current?.abort(); ctrl.current = null; setScanning(false); }, []);
  return { scanning, revision, error, scanAll, rescan, cancel };
}
