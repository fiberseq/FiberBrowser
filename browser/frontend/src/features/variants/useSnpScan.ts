import { DEFAULT_MAX_TERMINAL_GAP, maxTerminalGapOf } from '../../utils/readPolicyKey';
import { datasetPanelView } from '../../utils/panelScope';
import { variantScanTarget, variantScanIdentity } from './scanTarget';
import { useSplitPanelStore } from '../../stores/splitPanelStore';
/**
 * The SNP scan of the view: run when the view (or the dataset, or the thresholds) changes while the SNPs or
 * Combinations tab is shown and Auto is on, debounced, the previous request cancelled (the server stops reading the
 * BAM when its client goes away). A view scanned before with the same settings is not asked for again.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { scanSnps, type ScanTarget, type SnpParams, type SnpScan } from './api';
import type { PanelConfig } from '../../types';
import type { Dataset } from '../../types/dataset';
import { trimScan, updateVariantsState, useVariantsStore } from './variantsState';
import { hasVariantLayers } from '../fiberhmmLayers/model';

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
  ]);
}

const scanned = new Map<string, string>();   // client key -> server scan key

function isAbort(err: unknown): boolean {
  return (err as { name?: string } | null)?.name === 'AbortError';
}

/** The scan stored for this client key, only if it was asked under this read population: the server's scan key can
 *  name the latest of several populations (a bigBed layer scan; a restored session's stamp), and another population's
 *  scan is never this one's cached answer (merge audit 63 Codex 321 r2 #11). */
export function cachedScan(key: string, population: string) {
  const done = scanned.get(key);
  const scan = done ? useVariantsStore.getState().scans[done] : undefined;
  return scan && scan.population === population && scan.clientKey === key ? scan : undefined;
}

export function useSnpScan({ datasetId, params, autoScan, active }: {
  datasetId: string; params: SnpParams; autoScan: boolean; active: boolean;
}) {
  useSplitPanelStore(s => s.reads);
  // (Hide read lives in the read-actions store: a change re-reads the target, Codex 32 r3 #3)
  useReadActionsStore(s => s.excludedReadIds);
  const { chrom, start, end, genome, strand, readScope, panelKey, originPanelKey, duplicates, qcfail, identity, hiddenScope } = useBrowserStore(useShallow(s => {
    const view = variantScanTarget(s, datasetId);
    const activePanel = s.panels.find(p => p.id === datasetPanelView(s, datasetId).panelId);
    const activePanelKey = activePanel ? (activePanel.stateKey ?? activePanel.datasetId ?? activePanel.id) : datasetId;
    const serializedScope = (view.readIds !== undefined || view.exactReadIds || view.filterGroups?.length || view.excludeReadIds?.length)
      ? JSON.stringify({
        ...(view.readIds !== undefined ? { readIds: view.readIds } : {}),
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
      identity: variantScanIdentity(s, datasetId) + (s.minFootprints === -1 ? '|uncalled' : s.minFootprints !== 5 ? `|minfp${s.minFootprints}` : '')
        + (s.minFpQuality > 0 ? `|fpq${s.minFpQuality}` : '') + (s.spanningOnly ? '|spanning' : '')
        + (maxTerminalGapOf(s) !== DEFAULT_MAX_TERMINAL_GAP ? `|gap${maxTerminalGapOf(s)}` : '')
        + (view.strand ? `|strand:${view.strand}` : ''),
    };
  }));
  const target = useMemo<ScanTarget | null>(() => {
    if (!datasetId || !chrom) return null;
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
  }, [datasetId, chrom, start, end, genome, strand, readScope, panelKey, hiddenScope]);
  const key = target ? clientScanKey(target, params, duplicates, identity, qcfail) : '';
  // The read population a scan is asked under (Max gap, Min footprints, quality, Spanning, the read subset and the
  // duplicate / QC-fail toggles): stamped on each scan, so a stale one is never actionable (merge audit 63 Codex 321 r1 #14).
  const population = JSON.stringify([identity, readScope, duplicates, qcfail]);
  const populationRef = useRef(population);
  populationRef.current = population;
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
    try {
      const asked = populationRef.current;
      const response = await scanSnps(target, params, duplicates, ctrl.signal);
      const scan = { ...response, target, clientKey: runKey, population: asked };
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
      }
    }
  }, [target, params, duplicates, key, originPanelKey]);

  // A view scanned before: its result at once (rebinding target & clientKey so revisiting one
  // panel's cached scan never restores another panel's cleared restricted entry; Round 40 M7).
  useEffect(() => {
    const cached = cachedScan(key, populationRef.current);
    if (cached && target) {
      const scan = { ...cached, target, clientKey: key };
      useVariantsStore.getState().putScan(scan, originPanelKey);
      setStatus({ kind: 'done', scan });
    }
  }, [key, originPanelKey, target]);

  useEffect(() => {
    if (!active || !autoScan || !target) return;
    if (cachedScan(key, populationRef.current)) return;
    const ctrl = new AbortController();
    const timer = window.setTimeout(() => { void run(ctrl); }, SCAN_DEBOUNCE_MS);
    return () => { window.clearTimeout(timer); ctrl.abort(); };
  }, [active, autoScan, key, run, target]);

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
  return { target, status, scanNow, cancel, reset, duplicates, scanKey: key, population };
}
