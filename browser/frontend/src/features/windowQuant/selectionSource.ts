/**
 * Quantify by selection in the browser: the selected classes' per-read states (one /api/features/states request per
 * selection, shared by the groups and the measures), the "Selected classes" measure source, and the hook
 * useWindowQuant calls for the groups (selection.ts does the maths).
 */
import { useEffect, useMemo, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { getFeatureStates, spanningView, stateRefBody, variantStatesPolicyKey, type FeatureStates } from '../../api/features';
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { useConsensusViewStore } from '../../stores/consensusViewStore';
import { signalFilterUrl } from '../../utils/signalFilters';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { featureHasStates, featureHere, type FeatureRef } from '../../stores/featureStore';
import { sameChrom } from '../../utils/chromAliases';
import { CLASS_SELECT_DEFAULTS, type ClassColumn } from '../classSelect/model';
import type { Assignments, GroupPanel, QuantGroupDef } from './engine';
import { registerMeasureSource } from './measures';
import { hiddenReadIds, hiddenReadsKey } from './readBasis';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { idSetHas, qnameOfId, recordKey } from '../../utils/recordKeys';
import { stripSegmentSuffix } from '../../components/tracks/read-track/readFilter';
import {
  foldSelection, selectionGroups, selectionMeasureDefs, selectionPlan, selectionShareData, SELECTION_SOURCE, type SelectionPlan,
} from './selection';

/** The selected classes usable here: on the view's chromosome, with per-read states. */
export function selectionRefsInView(s: Pick<BrowserState, 'selectedFeatures' | 'chrom'>): FeatureRef[] {
  return (s.selectedFeatures ?? []).filter(f => featureHere(f, s.chrom, sameChrom) && featureHasStates(f));
}

/** JSON with sorted keys (a state spec's identity does not depend on its key order). */
const sortedJson = (v: unknown): string => JSON.stringify(v, (_k, x) => (x && typeof x === 'object' && !Array.isArray(x)
  ? Object.fromEntries(Object.keys(x as Record<string, unknown>).sort().map(k => [k, (x as Record<string, unknown>)[k]])) : x));

/** The read settings a states request is answered under: the server's confirmed quality filters and workspace read
 *  settings (key and revision: not the local edit, which a request sent before the settings POST applies would answer
 *  under the old settings, and never be asked again), the refresh generation the confirmation bumps, and what the
 *  request's URL carries (signal filters, "all reads, including uncalled"). */
export const selectionSettingsKey = (s: Pick<BrowserState, 'refreshGeneration'> & Partial<Pick<BrowserState, 'spanningOnly' | 'chrom' | 'start' | 'end'>>): string => {
  const q = useConfirmedQualityFilters.getState(), r = useConfirmedReadSettings.getState();
  // With Spanning reads only, the view the request carries (its reads are those spanning it; Codex r2 #8).
  const view = 'spanningOnly' in s ? spanningView(s as Pick<BrowserState, 'spanningOnly' | 'chrom' | 'start' | 'end'>) : spanningView();
  return sortedJson([[q.key, q.revision], [r.legacy, r.readEnd, r.revision], s.refreshGeneration ?? 0, signalFilterUrl('/api/features/states'),
    variantStatesPolicyKey(), view.view ?? null]);
};

/** The class runs' membership revision (a catalog reload after the assignment stringency changed, a curation edit). */
export const selectionMembershipKey = (cv: { jobId: string | null; curation: { revision: number } | null; catalogRevision: number }): string =>
  `${cv.jobId ?? ''}:${cv.curation?.revision ?? 0}:${cv.catalogRevision}`;

/**
 * Everything the selected classes' states depend on: the refs as the providers get them (a hub hit's state spec
 * included), the membership revision and the read settings. The states cache, the groups and the measure source's
 * signature (part of the card's load key) all use it, so a change to any input asks again.
 */
export function selectionStatesIdentity(refs: FeatureRef[], s: Pick<BrowserState, 'refreshGeneration'> = useBrowserStore.getState(),
  cv = useConsensusViewStore.getState()): string {
  return JSON.stringify([refs.map(f => sortedJson(stateRefBody(f))), selectionMembershipKey(cv), selectionSettingsKey(s)]);
}

const STATES = new Map<string, { at: number; p: Promise<FeatureStates> }>();
/** The groups and the measures of one computation share a request; a later one (the reads may have changed) asks again. */
const STATES_TTL_MS = 30_000;

/** The raw states of these refs (one request per selection; a failed one is forgotten so a retry asks again). */
export function selectionStates(refs: FeatureRef[]): Promise<FeatureStates> {
  const key = selectionStatesIdentity(refs);
  const hit = STATES.get(key);
  if (hit && Date.now() - hit.at < STATES_TTL_MS) return hit.p;
  const p = getFeatureStates(refs);
  STATES.set(key, { at: Date.now(), p });
  p.catch(() => { if (STATES.get(key)?.p === p) STATES.delete(key); });
  if (STATES.size > 8) STATES.delete(STATES.keys().next().value as string);
  return p;
}

/** The states without the reads hidden with Hide read in a dataset's panels (as Quantify's fresh samples leave them
 *  out, readBasis.ts hiddenReadIds): those reads count in no selection share. */
export function withoutHiddenReads(states: FeatureStates, panels: ReadonlyArray<{ key: string; datasetId: string }>): FeatureStates {
  let changed = false;
  const by: FeatureStates['by_dataset'] = {};
  // The features' per-dataset member / evaluated counts lose the hidden reads too, so a class's prevalence is over the
  // reads left (merge audit 63 Codex r2 #2).
  const features = (states.features ?? []).map(f => ({ ...f, members: { ...(f.members ?? {}) }, evaluated: { ...(f.evaluated ?? {}) } }));
  for (const [ds, reads] of Object.entries(states.by_dataset ?? {})) {
    const hidden = hiddenReadIds(panels.filter(p => p.datasetId === ds).map(p => p.key));
    if (!hidden.size) { by[ds] = reads; continue; }
    // As the read track matches its exclusions (idSetHas): the read's name, the QNAME inside a lifted record key
    // (lift-record:v1 …) or analysis id, or its record key.
    const kept: Record<string, string> = {};
    for (const [read, pattern] of Object.entries(reads)) {
      // (a split read's segment ids, r1_1, are hidden with their read, as the read track's stripSegmentSuffix: r2 #16)
      if (!idSetHas(hidden, [read, qnameOfId(read), stripSegmentSuffix(read)], recordKey(read))) { kept[read] = pattern; continue; }
      changed = true;
      [...pattern].forEach((c, i) => {
        const f = features[i];
        if (!f || (c !== '1' && c !== '0')) return;
        if (f.evaluated[ds] != null) f.evaluated[ds] = Math.max(0, f.evaluated[ds] - 1);
        if (c === '1' && f.members[ds] != null) f.members[ds] = Math.max(0, f.members[ds] - 1);
      });
    }
    by[ds] = kept;
  }
  return changed ? { ...states, features, by_dataset: by } : states;
}

/** Every read panel of the browser ({key, datasetId}): Hide read in any panel of a dataset leaves the read out of the
 *  selection's states (as Python's hidden_reads, selectionParity.ts hiddenReadsByDataset), not only in the panels the
 *  card targets, so a hidden read of another dataset forms no group either (audit 63 C-15). */
export function allReadPanels(s: Pick<BrowserState, 'panels' | 'datasets'> = useBrowserStore.getState()): Array<{ key: string; datasetId: string }> {
  const out = new Map<string, string>();
  for (const d of s.datasets ?? []) out.set(d.id, d.id);
  for (const p of (s.panels ?? []) as Array<{ stateKey?: string | null; datasetId?: string | null }>) {
    if (p.datasetId) out.set(p.stateKey ?? p.datasetId, p.datasetId);
  }
  return [...out].map(([key, datasetId]) => ({ key, datasetId }));
}

/** For tests: forget the cached states. */
export function clearSelectionStatesForTests(): void { STATES.clear(); }

registerMeasureSource({
  id: SELECTION_SOURCE, label: 'Selected classes', order: 15,
  list: ctx => {
    const refs = selectionRefsInView(ctx.state);
    return refs.length ? selectionMeasureDefs(foldSelection({ features: [], by_dataset: {} }, refs).columns) : [];
  },
  load: async (measures, ctx) => {
    const refs = selectionRefsInView(ctx.state);
    if (!refs.length) return {};
    const { columns, folded } = foldSelection(withoutHiddenReads(await selectionStates(refs), [...(ctx.allReads?.panels ?? []), ...allReadPanels()]), refs);
    return selectionShareData(folded, columns, measures.map(m => m.id));
  },
  // Live settings and membership (ctx.state is the context's snapshot of the selection), and the reads hidden with
  // Hide read in the panels in view.
  signature: ctx => JSON.stringify([selectionStatesIdentity(selectionRefsInView(ctx.state)),
    hiddenReadsKey([...(ctx.allReads?.panels ?? []).map(p => p.key), ...allReadPanels().map(p => p.key)])]),
});

export interface SelectionGroupsState {
  plan: SelectionPlan | null;
  groups: QuantGroupDef[];
  assignments: Assignments;
  /** Reading the states. */
  loading: boolean;
  blocker: string | null;
  /** Changes when the groups change (part of the card's request key). */
  signature: string;
}

const EMPTY: SelectionGroupsState = { plan: null, groups: [], assignments: {}, loading: false, blocker: null, signature: '' };

/** The selection groups for the panels in view (enabled: comparison 'selection'). */
export function useSelectionGroups(enabled: boolean, groupBy: readonly string[] | undefined, panels: GroupPanel[]): SelectionGroupsState {
  const { selected, chrom, params } = useBrowserStore(useShallow(s => ({ selected: s.selectedFeatures, chrom: s.chrom, params: s.classSelectParams ?? CLASS_SELECT_DEFAULTS })));
  const refs = useMemo(() => selectionRefsInView({ selectedFeatures: selected, chrom }), [selected, chrom]);
  const columns: ClassColumn[] = useMemo(() => foldSelection({ features: [], by_dataset: {} }, refs).columns, [refs]);
  const plan = useMemo(() => selectionPlan(columns, groupBy, params.maxK), [columns, groupBy, params.maxK]);
  // Subscribed here (the card's host re-renders, so its load key re-reads the source signature too).
  const settings = useBrowserStore(s => selectionSettingsKey(s));
  const confirmed = useConfirmedQualityFilters(q => `${q.key}:${q.revision}`);
  const readSettings = useConfirmedReadSettings(r => `${r.legacy}:${r.readEnd}:${r.revision}`);
  const membership = useConsensusViewStore(selectionMembershipKey);
  const key = useMemo(() => selectionStatesIdentity(refs), [refs, settings, confirmed, readSettings, membership]);   // eslint-disable-line react-hooks/exhaustive-deps
  const [states, setStates] = useState<{ key: string; raw: FeatureStates | null; error: string | null }>({ key: '', raw: null, error: null });
  useEffect(() => {
    if (!enabled || !refs.length || plan.blocker) return;
    let alive = true;
    selectionStates(refs).then(raw => { if (alive) setStates({ key, raw, error: null }); },
      e => { if (alive) setStates({ key, raw: null, error: String((e as Error).message ?? e).replace(/^API error \d+: /, '') }); });
    return () => { alive = false; };
  }, [enabled, key, plan.blocker]);   // eslint-disable-line react-hooks/exhaustive-deps
  const datasetsKey = panels.map(p => `${p.datasetId}:${p.color ?? ''}`).join(',');
  // Hide read: the groups leave out the reads hidden in the panels in view, as the selection measures and Python do
  // (withoutHiddenReads), and change when one is hidden or shown again.
  const storePanels = useBrowserStore(useShallow(s => allReadPanels(s).map(p => `${p.key}\u0001${p.datasetId}`))).map(k => {
    const [key, datasetId] = k.split('\u0001');
    return { key, datasetId };
  });
  const hidePanels = [...panels, ...storePanels];
  const hiddenKey = useReadActionsStore(st => (void st.excludedReadIds, hiddenReadsKey(hidePanels.map(p => p.key))));
  return useMemo(() => {
    if (!enabled) return EMPTY;
    if (plan.blocker) return { ...EMPTY, plan, blocker: plan.blocker };
    if (states.key !== key) return { ...EMPTY, plan, loading: true };
    if (states.error) return { ...EMPTY, plan, blocker: `Could not read the selected classes' states: ${states.error}` };
    const seen = new Set<string>();
    const datasets = panels.filter(p => (seen.has(p.datasetId) ? false : (seen.add(p.datasetId), true)))
      .map(p => ({ id: p.datasetId, label: p.datasetLabel ?? p.label, color: p.color }));
    const { folded } = foldSelection(withoutHiddenReads(states.raw!, hidePanels), refs);
    const out = selectionGroups(folded, plan, { notCovered: params.notCovered, datasets });
    const blocker = out.groups.length ? null : 'Quantify by selection: no dataset panel here has reads with a state at the selected classes.';
    return { plan, groups: out.groups, assignments: out.assignments, loading: false, blocker,
      signature: JSON.stringify([key, plan.groupIdx, plan.mode, params.notCovered, datasetsKey, hiddenKey]) };
  }, [enabled, plan, states, key, params.notCovered, datasetsKey, hiddenKey]);   // eslint-disable-line react-hooks/exhaustive-deps
}
