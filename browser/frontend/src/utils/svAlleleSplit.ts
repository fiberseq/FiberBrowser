import { normalizeSvConflictOptions, type SvConflictOptions, type SvConflictReason } from './svConflicts';
/**
 * "Split by this SV" (fb-n9-sv): group a panel's reads in view by one SV's
 * allele (0 carriers, 1 reference, 2 not informative) through the existing
 * cluster machinery, so everything downstream works per group. The server
 * classifies every read in view (not only the display sample):
 * POST /api/sv/split.
 */
import { fetchJson } from '../api/sharedFetch';
import { useBrowserStore } from '../stores/browserStore';
import { seedHistoryBaseline } from '../stores/historySlice';
import { useSplitPanelStore } from '../stores/splitPanelStore';
import { useReadActionsStore } from '../stores/readActionsStore';
import { clusterWindows } from './clusterTargets';
import { targetPanelView } from './panelScope';
import { signalFilterUrl } from './signalFilters';
import { hiddenReadsByDataset } from './hiddenReads';
import { qualityFiltersCanDropReads, workspaceSettingsKeyNow } from '../features/variants/workspaceSettingsKey';
import type { SvSplitDef } from '../stores/svSlice';
import { SV_SPAN_MARGIN, svAlleleLabel } from '../components/tracks/read-track/svDrawing';
import type { SvCluster } from '../components/tracks/read-track/types';

export const SV_GROUP_LABELS: Record<number, string> = { 0: 'Carriers', 1: 'Reference', 2: 'Not informative' };
type SvSplitAllele = Pick<SvCluster, 't' | 'ref' | 'len'> & Partial<Pick<SvCluster, 'end'>>;

export interface SvSplitResponse {
  assignments: Record<string, number>;
  counts: [number, number, number];
  label: string;
  margin: number;
  evidence_levels?: Record<string, 'confirmed' | 'putative' | 'conflicting' | 'ambiguous' | null>;
  evidence_reasons?: Record<string, SvConflictReason>;
  evidence_counts?: { confirmed: number; putative: number; conflicting?: number; ambiguous: number };
}

export interface SvSplitTarget {
  stateKey: string;
  datasetId: string;
  chrom: string;
  viewStart: number;
  viewEnd: number;
  readIds?: string[];
  exactReadIds?: boolean;
  filterGroups?: string[][];
  excludeReadIds?: string[];
  includePutative?: boolean;
  includeAmbiguous?: boolean;
  includeConflicting?: boolean;
  conflictOptions?: SvConflictOptions;
}

/**
 * The displayed cohort of a split's panel: its read subset (a "Split into panels" panel's reads) and its reads hidden
 * with Hide read. Only these are classified and counted (analyses read the displayed reads; Codex audit 63 G5 guard);
 * a read shown again later is classified then (useSvSplitRefresh follows cohortKey).
 */
export function svSplitCohort(stateKey: string, datasetId: string): { read_ids?: string[]; hidden_read_ids?: string[]; strand?: 'CT' | 'GA'; key: string } {
  const s = useBrowserStore.getState();
  const panel = s.panels.find(p => ((p as { stateKey?: string | null }).stateKey ?? p.datasetId) === stateKey && p.datasetId === datasetId)
    ?? s.panels.find(p => p.id === stateKey);
  const own = panel ? clusterWindows({ ...s, panels: [panel], selectedDatasets: new Set() } as never, [datasetId])[0] : undefined;
  const readIds = own?.read_ids !== undefined ? [...own.read_ids].sort() : undefined;
  const strand = panel?.strand === 'CT' || panel?.strand === 'GA' ? panel.strand : undefined;
  // (the dataset's hidden reads under the any-panel rule: a read hidden in another panel of it is hidden here too;
  // Codex 321 r1 #16)
  const hidden = [...new Set([...(hiddenReadsByDataset(s)[datasetId] ?? []), ...(useReadActionsStore.getState().excludedReadIds[stateKey] ?? [])])].sort();
  // (the key holds every read filter the request carries too: Min footprints, footprint quality, signal filters,
  // Spanning, and confirmed workspace read settings; a change of any of them reclassifies, G6 #8)
  return { ...(readIds ? { read_ids: readIds } : {}), ...(hidden.length ? { hidden_read_ids: hidden } : {}),
    ...(strand ? { strand } : {}),
    key: JSON.stringify([readIds ?? null, hidden, strand ?? null, signalFilterUrl('/api/sv/split'), workspaceSettingsKeyNow()]) };
}

export function requestSvSplit(
  target: SvSplitTarget,
  sv: SvSplitAllele,
  margin = SV_SPAN_MARGIN,
  signal?: AbortSignal,
  includeDuplicates = Boolean(useBrowserStore.getState().showDuplicateReads),
  includeQcFail = Boolean(useBrowserStore.getState().showQcFailReads),
): Promise<SvSplitResponse> {
  return fetchJson<SvSplitResponse>('/api/sv/split', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      dataset_id: target.datasetId, chrom: target.chrom, start: Math.floor(target.viewStart), end: Math.ceil(target.viewEnd),
      t: sv.t, ref: sv.ref, len: sv.len, margin,
      ...(({ key: _k, ...cohort }) => cohort)(svSplitCohort(target.stateKey, target.datasetId)),
      ref_end: sv.end,
      ...(target.readIds !== undefined ? { read_ids: target.readIds } : {}),
      ...(target.exactReadIds ? { exact_read_ids: true } : {}),
      ...(target.filterGroups?.length ? { filter_groups: target.filterGroups } : {}),
      ...(target.excludeReadIds?.length ? { exclude_read_ids: target.excludeReadIds } : {}),
      // Reads the panel shows: duplicates too when they are on (else they'd get no group).
      include_duplicates: includeDuplicates,
      include_qcfail: includeQcFail,
      include_putative: target.includePutative ?? true,
      include_ambiguous: Boolean(target.includeAmbiguous),
      include_conflicting: Boolean(target.includeConflicting),
      conflict_options: target.conflictOptions ?? useBrowserStore.getState().svConflictOptions,
    }),
    signal,
  });
}

export function svSplitDef(
  target: SvSplitTarget,
  sv: SvSplitAllele,
  response: SvSplitResponse,
  includeDuplicates = Boolean(useBrowserStore.getState().showDuplicateReads),
  includeQcFail = Boolean(useBrowserStore.getState().showQcFailReads),
): SvSplitDef {
  return {
    datasetId: target.datasetId, chrom: target.chrom, t: sv.t, ref: sv.ref, len: sv.len,
    end: sv.end ?? (sv.t === 'D' ? sv.ref + sv.len : sv.ref),
    margin: response.margin ?? SV_SPAN_MARGIN,
    label: svAlleleLabel(sv.t, sv.ref, sv.len, target.chrom),
    counts: response.counts,
    viewStart: target.viewStart, viewEnd: target.viewEnd,
    includeDuplicates,
    includeQcFail,
    cohortKey: svSplitCohort(target.stateKey, target.datasetId).key,
    includePutative: target.includePutative ?? true,
    includeAmbiguous: Boolean(target.includeAmbiguous),
    includeConflicting: Boolean(target.includeConflicting),
    conflictOptions: normalizeSvConflictOptions(target.conflictOptions ?? useBrowserStore.getState().svConflictOptions),
    evidenceReasons: response.evidence_reasons,
    evidenceCounts: response.evidence_counts,
    evidenceLevels: response.evidence_levels,
  };
}

/** Put a split's groups in the store, as a clustering run would (one undo step). */
export function applySvSplit(stateKey: string, def: SvSplitDef, assignments: Record<string, number>): void {
  const store = useBrowserStore.getState();
  // A step to return to (an empty history, or changes since the last step), before any of the split's changes.
  seedHistoryBaseline(store, 'Before split by SV allele', 'clustering');
  // Allele groups are the panel's own (not another sample's cluster numbers): a label space of its own from this write
  // on, so its order never reaches the panels of the clustering it replaces.
  store.setClusterAssignments(stateKey, assignments, { svSplit: true, labelSpace: `sv:${stateKey}` });
  store.setClusterOrder(stateKey, [0, 1, 2]);
  // (Part of this step: its own "Set cluster focus" step made Undo after a split take two presses.)
  store.setClusterFocus(stateKey, null, { record: false });
  store.clearClusterSelection(stateKey);
  // An allele is not an accessibility pattern: never re-derived on pan.
  store.setDynamicClustering(false);
  store.setClusterPatterns({});
  store.setClusterCentroids({}, []);
  store.setClusterPeakRegions([]);
  store.setSvSplit(stateKey, def, evidenceGroupLabels(def));
  store.pushSnapshot(`Split by SV allele: ${def.label}`);
}

function evidenceGroupLabels(def: SvSplitDef): Record<number, string> {
  if (!def.evidenceCounts) return SV_GROUP_LABELS;
  const counts = def.evidenceCounts;
  const excluded = [!def.includePutative ? `${counts.putative} putative` : null,
    !def.includeConflicting ? `${counts.conflicting ?? 0} conflicting (supporting clip aligns elsewhere)` : null,
    !def.includeAmbiguous ? `${counts.ambiguous} ambiguous` : null].filter(Boolean);
  return { ...SV_GROUP_LABELS,
    0: `Confirmed (${counts.confirmed})${def.includePutative ? ` + putative (${counts.putative})` : ''}${def.includeConflicting ? ` + conflicting (${counts.conflicting ?? 0}; clip aligns elsewhere)` : ''}${def.includeAmbiguous ? ` + ambiguous (${counts.ambiguous})` : ''}`,
    2: `Not informative${excluded.length ? ` (${excluded.join(', ')})` : ''}`,
  };
}

const initialRequests = new Map<string, symbol>();

/** The view the split's panel shows now (its chromosome and span), or null when no panel is the split's. */
function shownSplitView(stateKey: string, datasetId: string): string | null {
  const s = useBrowserStore.getState();
  const panel = s.panels.find(p => ((p as { stateKey?: string | null }).stateKey ?? p.datasetId) === stateKey && p.datasetId === datasetId)
    ?? s.panels.find(p => p.id === stateKey);
  if (!panel) return null;
  const v = targetPanelView(s, panel.id);
  return JSON.stringify([v.chrom, Math.floor(v.start), Math.ceil(v.end)]);
}

export async function splitBySv(target: SvSplitTarget, sv: SvSplitAllele): Promise<SvSplitDef> {
  target = { ...target, conflictOptions: normalizeSvConflictOptions(target.conflictOptions ?? useBrowserStore.getState().svConflictOptions) };
  const request = Symbol();
  initialRequests.set(target.stateKey, request);
  let response: SvSplitResponse;
  let includeDuplicates: boolean;
  let includeQcFail: boolean;
  let cohortKey: string;
  // (with Spanning reads only, the panel's view is part of the read set: a view moved while the split was asked
  // makes its answer obsolete, never installed, recorded or opened as a dialog; Codex audit 63 G8 #6)
  const viewAsked = shownSplitView(target.stateKey, target.datasetId);
  // (asked again when the duplicate/qcfail setting or the displayed cohort changed while it was asked: G6 #7)
  do {
    const st = useBrowserStore.getState();
    includeDuplicates = Boolean(st.showDuplicateReads);
    includeQcFail = Boolean(st.showQcFailReads);
    cohortKey = svSplitCohort(target.stateKey, target.datasetId).key;
    response = await requestSvSplit(target, sv, SV_SPAN_MARGIN, undefined, includeDuplicates, includeQcFail);
    if (initialRequests.get(target.stateKey) !== request) throw new Error('SV split superseded');
    const curState = useBrowserStore.getState();
    if ((curState.spanningOnly || qualityFiltersCanDropReads(curState)) && shownSplitView(target.stateKey, target.datasetId) !== viewAsked) {
      initialRequests.delete(target.stateKey);
      throw new Error('The view moved while the split was asked (the reads shown changed). Split again here.');
    }
  } while (
    includeDuplicates !== Boolean(useBrowserStore.getState().showDuplicateReads)
    || includeQcFail !== Boolean(useBrowserStore.getState().showQcFailReads)
    || cohortKey !== svSplitCohort(target.stateKey, target.datasetId).key
  );
  initialRequests.delete(target.stateKey);
  const def = { ...svSplitDef(target, sv, response, includeDuplicates, includeQcFail), cohortKey };
  applySvSplit(target.stateKey, def, response.assignments);
  return def;
}

/**
 * "Split into panels by this SV": the panel's reads grouped by the SV's allele, then straight to the
 * panel-count dialog for one panel per group (Carriers / Reference / Not informative; an insertion's
 * Carriers open with the insert expanded, components/controls/SplitPanelsDialog.tsx).
 */
export async function splitIntoPanelsBySv(target: SvSplitTarget, sv: SvSplitAllele, panelId: string): Promise<SvSplitDef> {
  const def = await splitBySv(target, sv);
  useSplitPanelStore.getState().request({ kind: 'frozen', panelId, title: def.label }, [panelId]);
  return def;
}

/**
 * The reads of a new view, classified for an active split and merged into
 * its groups (reads that left the view keep theirs). A visibility-policy
 * change replaces the cohort so hidden reads cannot survive in exports.
 * Not an undo step.
 */
export async function refreshSvSplit(target: SvSplitTarget, def: SvSplitDef, signal?: AbortSignal): Promise<void> {
  if (def.frozenImport) return;
  const { showQcFailReads, showDuplicateReads } = useBrowserStore.getState();
  const cohortKey = svSplitCohort(target.stateKey, target.datasetId).key;
  const includeQcFail = Boolean(showQcFailReads);
  const includeDuplicates = Boolean(showDuplicateReads);
  const response = await requestSvSplit({ ...target, includePutative: Boolean(def.includePutative), includeAmbiguous: Boolean(def.includeAmbiguous), includeConflicting: Boolean(def.includeConflicting), conflictOptions: def.conflictOptions ?? normalizeSvConflictOptions({ enabled: false }) }, def, def.margin, signal, includeDuplicates, includeQcFail);
  const store = useBrowserStore.getState();
  if (signal?.aborted || store.svSplits[target.stateKey] !== def
      || Boolean(store.showDuplicateReads) !== includeDuplicates || Boolean(store.showQcFailReads) !== includeQcFail) return;
  // A changed duplicate/QC-fail policy resets the groups (as 3.0.2): reads the panel no longer shows must not keep
  // an assignment, so exports match the reads shown. Otherwise retained assignments preserve groups when molecules
  // re-enter the view.
  // (an answer asked under another displayed cohort is dropped; a cohort change replaces the groups, so a read no longer
  // shown keeps no group in exports: G6 #7)
  if (svSplitCohort(target.stateKey, target.datasetId).key !== cohortKey) return;
  // (with Spanning reads only or a read-dropping workspace quality filter, another view is another read set too:
  // its answer replaces the groups instead of merging obsolete assignments into exports; G7 #4; 3.2.1 filter parity)
  const viewChangesPopulation = (Boolean(store.spanningOnly) || qualityFiltersCanDropReads(store))
    && (def.viewStart !== target.viewStart || def.viewEnd !== target.viewEnd || def.chrom !== target.chrom);
  const policyChanged = Boolean(def.includeQcFail) !== includeQcFail || Boolean(def.includeDuplicates) !== includeDuplicates
    || def.cohortKey !== cohortKey || viewChangesPopulation;
  const merged = { ...(policyChanged ? {} : (store.clusterAssignments[target.stateKey] ?? {})), ...response.assignments };
  // Counts describe only this response's region and visibility settings.
  const counts = response.counts;
  store.setClusterAssignments(target.stateKey, merged, { svSplit: true, mirror: false });
  const updated = {
    ...def, counts, viewStart: target.viewStart, viewEnd: target.viewEnd,
    includeDuplicates,
    includeQcFail,
    cohortKey,
    evidenceCounts: response.evidence_counts,
    evidenceLevels: response.evidence_levels,
    evidenceReasons: response.evidence_reasons,
  };
  store.setSvSplit(target.stateKey, updated, evidenceGroupLabels(updated));
}

/** "Clear SV split": this panel's groups, names and split go (one undo step); other panels keep theirs. */
export function clearSvSplit(stateKey: string): void {
  initialRequests.delete(stateKey);
  const store = useBrowserStore.getState();
  if (!store.svSplits[stateKey]) return;
  seedHistoryBaseline(store, 'Before clearing the SV split', 'clustering');
  store.setClusterAssignments(stateKey, {});
  store.setClusterOrder(stateKey, []);
  store.setClusterFocus(stateKey, null, { record: false });
  store.clearClusterSelection(stateKey);
  store.setSvSelectedCluster(stateKey, null);
  store.pushSnapshot('Clear SV split');
}
