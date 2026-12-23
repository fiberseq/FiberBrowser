import { DEFAULT_MAX_TERMINAL_GAP, maxTerminalGapOf } from '../../utils/readPolicyKey';
import { datasetPanelView } from '../../utils/panelScope';
import { displayedReadIds, variantScanTarget, variantScanIdentity } from './scanTarget';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
/**
 * The SNP scan of the view: run when the view (or the dataset, or the thresholds) changes while the SNPs or
 * Combinations tab is shown and Auto is on, debounced, the previous request cancelled (the server stops reading the
 * BAM when its client goes away). A view scanned before with the same settings is not asked for again.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { scanSnps, type ScanTarget, type SnpParams, type SnpScan } from './api';
import type { PanelConfig } from '../../types';
import type { Dataset } from '../../types/dataset';
import { trimScan, updateVariantsState, useVariantsStore } from './variantsState';
import { datasetVariantLayers, hasVariantLayers } from '../fiberhmmLayers/model';
import { qualityFiltersCanDropReads, useWorkspaceSettingsKey, workspaceSettingsKeyNow } from './workspaceSettingsKey';

/** A dataset that has SNPs to scan: a BAM, or a bigBed with a var layer (an SV-only bigBed has none: never a failure). */
export const snpCapable = (d: Parameters<typeof datasetVariantLayers>[0]): boolean =>
  !d || d.data_type !== 'bigbed' || datasetVariantLayers(d).var;

export const MAX_SCAN_SPAN = 300_000;
export const SCAN_DEBOUNCE_MS = 500;

export type ScanStatus =
  | { kind: 'idle' }
  | { kind: 'scanning' }
  | { kind: 'done'; scan: SnpScan }
  | { kind: 'too-wide'; message: string }
  | { kind: 'error'; message: string };

/** The BAM datasets (and bigBed datasets with FiberHMM variant layers) shown in read panels (the main view's first), and the one the panel scans. */
export function variantDatasets(panels: PanelConfig[], datasets: Dataset[]): Dataset[] {
  const shown = panels.filter(p => p.contentType === 'dataset' && p.datasetId ).map(p => p.datasetId!);
  // (BigBed datasets with FiberHMM var / sv layers too: the server answers from those layers.)
  const bam = datasets.filter(d => d.data_type === 'bam' || hasVariantLayers(d));
  const ordered = [...new Set(shown)].map(id => bam.find(d => d.id === id)).filter((d): d is Dataset => Boolean(d));
  return ordered.length ? ordered : bam;
}

export function chooseDataset(wanted: string | undefined, choices: Dataset[]): string {
  if (wanted && choices.some(d => d.id === wanted)) return wanted;
  return choices[0]?.id ?? '';
}

/** The read panel a dataset's grouping goes to (its main-view panel). */
export function panelForDataset(panels: PanelConfig[], datasetId: string): PanelConfig | undefined {
  const view = datasetPanelView({ ...useBrowserStore.getState(), panels }, datasetId);
  return panels.find(p => p.id === view.panelId);
}

/** A scan's identity on this page: the dataset (and its files: a reused id with other files is another scan), the
 * reference, the view and the settings. */
export function clientScanKey(target: ScanTarget, params: SnpParams, duplicates: boolean, identity = '', qcfail = false): string {
  const hasScope = target.readIds !== undefined || Boolean(target.filterGroups?.length) || Boolean(target.excludeReadIds?.length);
  return JSON.stringify([
    target.datasetId, identity, target.genome ?? null, target.readIds ?? null,
    target.chrom, Math.floor(target.start), Math.ceil(target.end), params, duplicates, qcfail,
    // Include exactReadIds, filterGroups, excludeReadIds, and DAF strand in client scan identity so switching
    // between exact vs ordinary, conjunctive groups, menu exclusions, or DAF strands never collides with stale scan cache (Round 37 H4 / Round 43 H11 / Round 44 H8).
    ...(target.exactReadIds ? ['exact'] : []),
    ...(target.filterGroups?.length ? [{ filterGroups: target.filterGroups }] : []),
    ...(target.excludeReadIds?.length ? [{ excludeReadIds: target.excludeReadIds }] : []),
    ...(target.strand ? [{ strand: target.strand }] : []),
    // (A subset scan is its panel's: another panel's same reads are scanned for it.)
    ...(hasScope && target.panelKey ? [target.panelKey] : []),
    // (A strand panel's scan is that strand's reads.)
    ...(target.strand ? [`strand:${target.strand}`] : []),
  ]);
}

function snpScanBasePopulation(s: BrowserState, datasetId: string): string {
  return variantScanIdentity(s, datasetId) + (s.minFootprints === -1 ? '|uncalled' : s.minFootprints !== 5 ? `|minfp${s.minFootprints}` : '')
    + (s.minFpQuality > 0 ? `|fpq${s.minFpQuality}` : '') + (s.spanningOnly ? '|spanning' : '')
    + (maxTerminalGapOf(s) !== DEFAULT_MAX_TERMINAL_GAP ? `|gap${maxTerminalGapOf(s)}` : '')
    // (the selected panel's DAF strand: another strand is another read set; 3.1.4 merge Codex #5)
    + (variantScanTarget(s, datasetId).strand ? `|strand${variantScanTarget(s, datasetId).strand}` : '');
}

/** The read population part of a scan's client key (clientScanKey ``identity``): the dataset's scan identity
 *  (variantScanIdentity: Hide read, signal filters...), Min footprints, footprint quality, Spanning, Max gap, and
 *  confirmed workspace read settings (quality filters, legacy inference, read-end cutoff). */
export function snpScanPopulation(s: BrowserState, datasetId: string): string {
  return `${snpScanBasePopulation(s, datasetId)}|ws:${workspaceSettingsKeyNow()}`;
}

/** A scan's read population, stamped on every scan this page asks for (the view's and Find's pooled scans): the
 *  population part of its identity, its read subset and the duplicate / QC-fail toggles. */
export function scanPopulationKey(s: BrowserState, datasetId: string): string {
  return JSON.stringify([snpScanPopulation(s, datasetId), displayedReadIds(s, datasetId) ?? null, Boolean(s.showDuplicateReads),
    Boolean(s.showQcFailReads)]);
}

/** Whether a scan on this page was read under the population shown now (its stamped population; with Spanning reads
 *  only, also the view its reads span). A scan with no stamp (the server's, fetched for the population shown, or one
 *  restored from a saved session) is taken as it is. */
export function scanIsCurrent(scan: { population?: string; clientKey?: string; region?: { chrom: string; start: number; end: number } } | null | undefined,
  s: BrowserState, datasetId: string): boolean {
  if (!scan) return false;
  if ((s.spanningOnly || qualityFiltersCanDropReads(s)) && scan.region && (scan.population || scan.clientKey)) {
    // (with Spanning reads only or a read-dropping workspace quality filter, a scan of another view is another read set)
    const v = variantScanTarget(s, datasetId);
    // (exact bounds: a read ending at the old end does not span a view one base wider; Codex 321 r2 #13)
    if (scan.region.chrom !== v.chrom || scan.region.start !== Math.floor(v.start) || scan.region.end !== Math.ceil(v.end)) return false;
  }
  if (scan.population) return scan.population === scanPopulationKey(s, datasetId);
  if (!scan.clientKey) return true;
  try {
    const k = JSON.parse(scan.clientKey) as unknown[];
    return k[0] === datasetId && k[1] === snpScanPopulation(s, datasetId)
      && JSON.stringify(k[3] ?? null) === JSON.stringify(displayedReadIds(s, datasetId) ?? null)
      && k[8] === Boolean(s.showDuplicateReads) && k[9] === Boolean(s.showQcFailReads);
  } catch { return false; }
}

const scanned = new Map<string, string>();   // client key -> server scan key

function isAbort(err: unknown): boolean {
  return (err as { name?: string } | null)?.name === 'AbortError';
}

/** The scan stored for this client key, only if it was asked under this read population: the server's scan key can
 *  name the latest of several populations (a bigBed layer scan; a restored session's stamp), and another population's
 *  scan is never this one's cached answer (merge audit 63 Codex 321 r2 #11). */
export function cachedScan(key: string, datasetId: string) {
  const done = scanned.get(key);
  const scan = done ? useVariantsStore.getState().scans[done] : undefined;
  return scan && scan.clientKey === key && scan.population && scanIsCurrent(scan, useBrowserStore.getState(), datasetId) ? scan : undefined;
}

export function useSnpScan({ datasetId, params, autoScan, active }: {
  datasetId: string; params: SnpParams; autoScan: boolean; active: boolean;
}) {
  useSplitPanelStore(s => s.reads);
  // (Hide read changes the scan's read set: its identity, variantScanIdentity, reads it; G6 #3)
  useReadActionsStore(s => s.excludedReadIds);
  const workspaceKey = useWorkspaceSettingsKey();
  const { chrom, start, end, genome, strand, readScope, panelKey, originPanelKey, duplicates, qcfail, baseIdentity, hiddenScope } = useBrowserStore(useShallow(s => {
    const view = variantScanTarget(s, datasetId);
    const activePanel = s.panels.find(p => p.id === datasetPanelView(s, datasetId).panelId);
    const activePanelKey = activePanel ? (activePanel.stateKey ?? activePanel.datasetId ?? activePanel.id) : datasetId;
    const effReadIds = displayedReadIds(s, datasetId) ?? view.readIds;
    const serializedScope = (effReadIds !== undefined || view.exactReadIds || view.filterGroups?.length || view.excludeReadIds?.length)
      ? JSON.stringify({
        ...(effReadIds !== undefined ? { readIds: effReadIds } : {}),
        ...(view.exactReadIds ? { exactReadIds: true } : {}),
        ...(view.filterGroups?.length ? { filterGroups: view.filterGroups } : {}),
        ...(view.excludeReadIds?.length ? { excludeReadIds: view.excludeReadIds } : {}),
      })
      : 'null';
    return {
      hiddenScope: JSON.stringify(view.hiddenReadIds ?? null),
      chrom: view.chrom, start: view.start, end: view.end, genome: view.genome, strand: view.strand, readScope: serializedScope,
      panelKey: view.panelKey, originPanelKey: view.panelKey ?? activePanelKey,
      duplicates: Boolean(s.showDuplicateReads), qcfail: Boolean(s.showQcFailReads),
      // Min footprints ("All reads, including uncalled", and its threshold) changes the read set of the scan.
      baseIdentity: snpScanBasePopulation(s, datasetId),
    };
  }));
  const identity = `${baseIdentity}|ws:${workspaceKey}`;
  // (an SV-only bigBed has no SNP scan: never asked, manual or Auto; Codex audit 63 G9 #10, as the pooled scans' G8 #12)
  const capable = useBrowserStore(s => snpCapable(s.datasets.find(d => d.id === datasetId)));
  const target = useMemo<ScanTarget | null>(() => {
    if (!capable || !datasetId || !chrom) return null;
    const parsedScope = readScope !== 'null'
      ? JSON.parse(readScope) as { readIds?: string[]; exactReadIds?: boolean; filterGroups?: string[][]; excludeReadIds?: string[] }
      : null;
    return {
      datasetId,
      chrom,
      ...(genome ? { genome } : {}),
      ...(strand ? { strand } : {}),
      ...(parsedScope ? { ...parsedScope, ...(panelKey ? { panelKey } : {}) } : {}),
      ...(hiddenScope !== 'null' ? { hiddenReadIds: JSON.parse(hiddenScope) as string[] } : {}),
      start: Math.floor(start),
      end: Math.ceil(end),
    };
  }, [capable, datasetId, chrom, start, end, genome, strand, readScope, panelKey, hiddenScope]);
  const key = target ? clientScanKey(target, params, duplicates, identity, qcfail) : '';
  const [status, setStatus] = useState<ScanStatus>({ kind: 'idle' });
  const controller = useRef<AbortController | null>(null);
  const currentKey = useRef(key);
  currentKey.current = key;

  const run = useCallback(async (signalFrom?: AbortController) => {
    if (!target) return;
    if (target.end - target.start > MAX_SCAN_SPAN) {
      setStatus({ kind: 'too-wide', message: `Zoom in to ${MAX_SCAN_SPAN / 1000} kb or less to find SNPs (the view is ${Math.round((target.end - target.start) / 1000).toLocaleString()} kb).` });
      return;
    }
    controller.current?.abort();
    const ctrl = signalFrom ?? new AbortController();
    controller.current = ctrl;
    const runKey = key;
    const store = useVariantsStore.getState();
    store.setScanning(target.datasetId, true);
    setStatus({ kind: 'scanning' });
    const population = scanPopulationKey(useBrowserStore.getState(), target.datasetId);   // (as asked: #7)
    try {
      const response = await scanSnps(target, params, duplicates, ctrl.signal);
      const scan = { ...response, target, clientKey: runKey, population };
      // Another view, dataset or setting since: this result is not the panel's any more.
      if (ctrl.signal.aborted || currentKey.current !== runKey) return;
      scanned.set(key, scan.scan_key);
      useVariantsStore.getState().putScan(scan, originPanelKey);
      updateVariantsState({ scan: trimScan(scan) });
      setStatus({ kind: 'done', scan });
    } catch (err) {
      if (isAbort(err) || ctrl.signal.aborted) return;
      setStatus({ kind: 'error', message: String((err as Error)?.message ?? err).replace(/^API error \d+: /, '') });
    } finally {
      if (controller.current === ctrl) {
        controller.current = null;
        useVariantsStore.getState().setScanning(target.datasetId, false);
        // (cancelled by a new view, dataset, setting or Hide read with no scan after it: not "Scanning" any more; G7 #16)
        if (ctrl.signal.aborted && currentKey.current !== runKey) setStatus(st => (st.kind === 'scanning' ? { kind: 'idle' } : st));
      }
    }
  }, [target, params, duplicates, key, originPanelKey]);

  // A view scanned before: its result at once (rebinding target & clientKey so revisiting one
  // panel's cached scan never restores another panel's cleared restricted entry; Round 40 M7).
  useEffect(() => {
    const cached = cachedScan(key, datasetId);
    if (cached && target) {
      const scan = { ...cached, target, clientKey: key };
      useVariantsStore.getState().putScan(scan, originPanelKey);
      setStatus({ kind: 'done', scan });
    }
  }, [key, datasetId, originPanelKey, target]);

  useEffect(() => {
    if (!active || !autoScan || !target) return;
    if (cachedScan(key, datasetId)) return;
    const ctrl = new AbortController();
    const timer = window.setTimeout(() => { void run(ctrl); }, SCAN_DEBOUNCE_MS);
    return () => { window.clearTimeout(timer); ctrl.abort(); };
  }, [active, autoScan, key, run, target, datasetId]);

  // A new view, dataset or setting cancels the scan running (a manual one too, with Auto off).
  useEffect(() => () => controller.current?.abort(), [key]);

  const scanNow = useCallback(() => { void run(); }, [run]);
  const cancel = useCallback(() => {
    controller.current?.abort();
    setStatus({ kind: 'idle' });
  }, []);
  /** "Clear": no result shown, nothing of this dataset's scans reused (Auto scans the view afresh). */
  const reset = useCallback(() => {
    controller.current?.abort();
    for (const k of [...scanned.keys()]) if ((JSON.parse(k) as unknown[])[0] === datasetId) scanned.delete(k);
    useVariantsStore.setState(s => ({
      latest: Object.fromEntries(Object.entries(s.latest).filter(([ds]) => ds !== datasetId && !ds.startsWith(`${datasetId}|`))),
      scans: Object.fromEntries(Object.entries(s.scans).filter(([, scan]) => scan.dataset_id !== datasetId)),
    }));
    setStatus({ kind: 'idle' });
  }, [datasetId]);
  return { target, status, scanNow, cancel, reset, duplicates, scanKey: key };
}
