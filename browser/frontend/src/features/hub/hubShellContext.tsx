/**
 * What every hub tab shares, owned by the shell (HubShell): the feature sets in scope (scan sets and the browser
 * providers' sets, one bounded page from /api/hub/hits/query), the scans, the notice line, the Scan dialog, the
 * conditioning set and the Associate / Overlay seeds, and the tab switch. Tabs read it with {@link useHubShell}.
 */
import { createContext, useContext, useEffect, useMemo, useState } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { isMetaChrom } from '../metaLocus/metaChrom';
import { refreshScans, restoreSessionScans, scanSets, useHubData, useProviderSets, withGraphGroups } from './hubData';
import { hitSelectionEntry, type HubSelected, type HubUi } from './hubState';
import { hubSelection, setHubSelection } from './hubSelectionStore';
import { useHubJob } from './hubJob';
import { useGraphStatusStore } from '../graphPanel/statusStore';
import { queryHubPage, pageSets, type HubPage } from './paging';
import type { FeatureHit, FeatureSet } from './types';
import type { AssocSeed } from './AssocTab';
import { takePendingAssocSeed, usePendingAssocSeed } from './assocSeedStore';
import type { OverlaySeed } from './OverlayTab';
import type { ScanInfo } from './api';

export const sameSel = (a: HubSelected, set: FeatureSet, hit: FeatureHit) => a.setId === set.setId && (a.hitId === hit.hitId || Boolean(hit.idAliases?.includes(a.hitId)));

export interface HubShellValue {
  view: { chrom: string; start: number; end: number };
  onMeta: boolean;
  sets: FeatureSet[];
  scans: ScanInfo[];
  page: HubPage | null;
  pageError: string;
  loadingPage: boolean;
  notice: string;
  setNotice: (s: string) => void;
  busy: boolean;
  setBusy: (b: boolean) => void;
  /** Run an action with the busy flag; its error (or `done`) goes to the notice line. */
  act: (fn: () => Promise<string | null> | string | null, done: string) => Promise<void>;
  setUi: (patch: Partial<HubUi>) => void;
  /** Show a tab (any registered id, or 'overview'). */
  setTab: (id: string) => void;
  condition: FeatureSet | null;
  setCondition: (s: FeatureSet | null) => void;
  assocSeed: AssocSeed | null;
  setAssocSeed: (s: AssocSeed | null) => void;
  overlaySeed: OverlaySeed | null;
  setOverlaySeed: (s: OverlaySeed | null) => void;
  openScanDialog: () => void;
}

export const HubShellContext = createContext<HubShellValue | null>(null);

export function useHubShell(): HubShellValue {
  const v = useContext(HubShellContext);
  if (!v) throw new Error('useHubShell outside the Feature hub shell');
  return v;
}

/** The shell's shared state and the hits page it keeps current (as the 3.1.1 hub body did, whatever the tab).
 * `metaAware` (the 3.2 shell, hub workspace flag on): on a meta-locus contig no hits are queried and tabs that read
 * real coordinates are disabled; off, the 3.1.1 behaviour is kept. */
export function useHubShellState(setTab: (id: string) => void, openScanDialog: () => void, metaAware = false): HubShellValue {
  const chrom = useBrowserStore(s => s.chrom);
  const start = useBrowserStore(s => s.start);
  const end = useBrowserStore(s => s.end);
  const datasets = useBrowserStore(s => s.datasets);
  const hub = useBrowserStore(s => s.featureHub);
  const setHub = useBrowserStore(s => s.setFeatureHub);
  const scans = useHubData(s => s.scans);
  const scanHitsBySet = useHubData(s => s.hits);
  const job = useHubJob(s => s.job);
  const [notice, setNotice] = useState('');
  const [page, setPage] = useState<HubPage | null>(null);
  const [pageError, setPageError] = useState('');
  const [loadingPage, setLoadingPage] = useState(false);
  const [busy, setBusy] = useState(false);
  const [condition, setCondition] = useState<FeatureSet | null>(null);
  const [assocSeed, setAssocSeed] = useState<AssocSeed | null>(() => takePendingAssocSeed());
  // A seed handed over while the hub is open (Variants › Compare › Associate with a class).
  const pendingSeed = usePendingAssocSeed(s => s.seed);
  useEffect(() => { if (pendingSeed) setAssocSeed(takePendingAssocSeed()); }, [pendingSeed]);
  const [overlaySeed, setOverlaySeed] = useState<OverlaySeed | null>(null);
  const view = useMemo(() => ({ chrom, start, end }), [chrom, start, end]);
  // A meta-locus contig is virtual: hub scan tables and provider states read real coordinates (no hits query there).
  const onMeta = metaAware && isMetaChrom(chrom);
  const providerSets = useProviderSets(view);
  const sessionScans = useMemo(() => hub.scans.map(s => s.path).join('\n'), [hub.scans]);

  // Reopen the session's scans (a restored session, a restarted server).
  useEffect(() => { void restoreSessionScans(); }, [sessionScans]);
  // A scan's columns follow its bindings: they change when datasets open or close.
  const scanKey = scans.map(s => `${s.scanId}:${s.manifestDigest}:${s.datasets.map(d => `${d.scanDataset}=${d.status}:${d.dataset ?? ''}`).join(',')}`).join('|');
  const datasetKey = datasets.map(d => `${d.id}:${(d.paths ?? [d.path]).join(',')}`).join('|');
  // Graph columns come with the hits: registering or removing a package reads them again.
  const graphKey = useGraphStatusStore(s => (s.status?.registrations ?? []).map(r => `${r.id}@${r.revisions.package}`).join(','));
  useEffect(() => { if (hub.scans.length) void refreshScans(); /* eslint-disable-next-line react-hooks/exhaustive-deps */ }, [datasetKey]);
  const jobDone = job && !['queued', 'running', 'cancelling'].includes(job.status) ? job.job_id + job.status : '';
  // Hits in view of the visible sets (debounced while browsing).
  useEffect(() => {
    if (onMeta) { setPage(null); setLoadingPage(false); setPageError(''); return; }
    const controller = new AbortController();
    setPage(null); setLoadingPage(true); setPageError('');
    const timer = setTimeout(() => {
      void queryHubPage(hub.ui, view, providerSets, hub.anchors, controller.signal).then(result => {
        if (controller.signal.aborted) return;
        setPage(result); setLoadingPage(false);
      }).catch(e => { if (!controller.signal.aborted) { setPageError(String((e as Error).message)); setLoadingPage(false); } });
    }, 150);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [view, hub.ui, hub.anchors, providerSets, scanKey, graphKey, jobDone, onMeta]);

  const sets: FeatureSet[] = useMemo(() => {
    if (page) return pageSets(page, scans, providerSets).map(set => withGraphGroups(set, datasets));
    const fromScans = scanSets(scans).map(s => ({ ...s, groups: [...s.groups, ...(scanHitsBySet[s.setId]?.groups ?? [])],
      source: { kind: 'inline' as const, hits: scanHitsBySet[s.setId]?.hits ?? [] } }));
    let remaining = hub.ui.pageSize ?? 100;
    return [...fromScans, ...providerSets].map(set => {
      if (set.source.kind !== 'inline') return set;
      const hits = set.source.hits.slice(0, remaining);
      remaining -= hits.length;
      return withGraphGroups({ ...set, source: { kind: 'inline', hits } }, datasets);
    });
  }, [scans, scanHitsBySet, providerSets, datasets, page, hub.ui.pageSize]);
  useEffect(() => {
    if (!page) return;
    const providers = sets.filter(set => set.provenance.producer === 'browser');
    const hits = Object.fromEntries(sets.filter(set => set.provenance.producer !== 'browser').map(set => [set.setId, {
      key: `${view.chrom}:${view.start}-${view.end}`, hits: set.source.kind === 'inline' ? set.source.hits : [], truncated: false,
    }]));
    useHubData.setState({ providers, hits });
    const current = hubSelection();
    let changed = false;
    const selected = current.map(old => {
      for (const set of sets) for (const hit of set.source.kind === 'inline' ? set.source.hits : []) {
        if (sameSel(old, set, hit) && (old.hitId !== hit.hitId || (!old.stateSpec && hit.stateSpec))) {
          changed = true; return hitSelectionEntry(set, hit);
        }
      }
      return old;
    });
    if (changed) setHubSelection(selected);
    /* eslint-disable-next-line react-hooks/exhaustive-deps */
  }, [page]);

  const setUi = (patch: Partial<HubUi>) => setHub(h => ({ ui: { ...h.ui, offset: 0, ...patch } }));
  const act = async (fn: () => Promise<string | null> | string | null, done: string) => {
    setBusy(true); setNotice('');
    try { const err = await fn(); setNotice(err ?? done); }
    catch (e) { setNotice(String((e as Error).message ?? e)); }
    finally { setBusy(false); }
  };
  return { view, onMeta, sets, scans, page, pageError, loadingPage, notice, setNotice, busy, setBusy, act, setUi, setTab,
    condition, setCondition, assocSeed, setAssocSeed, overlaySeed, setOverlaySeed, openScanDialog };
}
