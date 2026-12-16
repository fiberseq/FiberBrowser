/**
 * Min footprints' automatic relax, across every read panel in view (3.1.3). Min footprints is one value for the whole
 * view, so it relaxes only when every dataset panel with reads in view would otherwise be empty:
 * - to 0 ("every called read") when the untouched default (5) hid every read of every such panel, some for having
 *   fewer footprint calls (short reads, amplicons);
 * - to "All reads, including uncalled" when no read of any such panel has footprint calls (uncalled files: raw
 *   evidence), from the untouched default or its own relax to 0.
 * In a mixed view (a panel shows reads) nothing changes: the emptied panel keeps its card and its button, so the other
 * datasets' hidden reads never come back into their display and analyses. Per-dataset Min footprints is the 3.2
 * follow-up.
 */
import { useBrowserStore } from '../stores/browserStore';

/** A read panel's state for the relax: loading; reads shown; emptied by Min footprints (fewer calls, or all
 *  uncalled; with how many it hid); or no reads in view at all (does not count). */
export type PanelReadState =
  | { kind: 'pending' }
  | { kind: 'shown' }
  | { kind: 'none' }
  | { kind: 'few' | 'uncalled'; hidden: number; datasetId: string; label: string; scope?: string };

export const AUTO_RELAX_MIN_HIDDEN = 10;

/** A graph panel's relax state: pending through the whole load (topology, the read bindings, then the reads; audit 63
 *  B-M3: bindings still loading are not "no reads"); then shown when it draws reads, else none. */
export function graphRelaxKind(o: { topologyLoading: boolean; bindingsPending: boolean; readsLoading: boolean; readsAsked: boolean;
  readsAnswered: boolean; readCount: number }): 'pending' | 'shown' | 'none' {
  if (o.topologyLoading || o.bindingsPending || o.readsLoading || (o.readsAsked && !o.readsAnswered)) return 'pending';
  return o.readCount > 0 ? 'shown' : 'none';
}

/** Whether a footprint-quality filter is on (Min footprint quality, or an enabled layer quality rule): the server's
 *  uncalled and few-call counts are of original calls, so a view emptied under one is no positive evidence of an
 *  uncalled (or short-read) file and does not relax Min footprints (audit 63 B-M4). */
export function footprintQualityActive(minFpQuality: number | undefined,
  qualityFilters: ReadonlyArray<{ enabled?: boolean; minValue?: number; qualityName?: string; layer?: string | null } | null | undefined> | undefined): boolean {
  // A FIRE-layer rule (the default colormap's FIRE aq rule) gates MSPs, not footprint calls: it cannot empty a view of
  // footprint-called reads, so it is not a footprint-quality filter. Every other layer ('nuc', 'tf', '*', custom) is.
  return (Number(minFpQuality) || 0) > 0 || (qualityFilters ?? []).some(f => !!f && f.enabled !== false && Number(f.minValue) > 0 && !!f.qualityName
    && String(f.layer ?? '').toLowerCase() !== 'fire');
}

/** What the relax does for these panel states: nothing, relax to 0, or to All reads (with the panel it names).
 *  ``minHidden``: the hidden reads it takes (the store's minFootprintsAutoRelaxMin; 0 never relaxes). */
export function autoRelaxDecision(states: PanelReadState[], minHidden: number = AUTO_RELAX_MIN_HIDDEN): { to: 'zero' | 'all'; datasetId: string; label: string; hidden: number } | null {
  if (minHidden <= 0 || !states.length || states.some(s => s.kind === 'pending' || s.kind === 'shown')) return null;
  const emptied = states.filter((s): s is Extract<PanelReadState, { hidden: number }> => s.kind === 'few' || s.kind === 'uncalled');
  if (!emptied.length) return null;
  // Whole-view evidence (audit 63 B-M5): the hidden reads of every emptied panel of that kind count together (two
  // panels of six uncalled reads are twelve); the notice names the panel hiding most.
  // Repeated panels of one dataset over the same scope (``scope``: its locus) show the same reads: they count once
  // (the one hiding most); panels at other loci count apart (Codex r3 L1, r4 L1). Several datasets are named as such.
  // Overlapping loci of one dataset can hide the same reads: they count as one (the panel hiding most); only
  // disjoint loci add up (Codex r5 L1).
  const span = (scope?: string) => {
    const m = /^(.*):(-?\d+)-(-?\d+)$/.exec(scope ?? '');
    return m ? { chrom: m[1], start: Number(m[2]), end: Number(m[3]) } : null;
  };
  const pick = (kind: 'few' | 'uncalled') => {
    // Every intersecting panel of a dataset joins one group (transitively, whatever the panel order: Codex r6 L1).
    const items = emptied.filter(s => s.kind === kind).map(s => ({ s, sp: span(s.scope) }));
    const parent = items.map((_x, i) => i);
    const root = (i: number): number => (parent[i] === i ? i : (parent[i] = root(parent[i])));
    const touches = (a: typeof items[number], b: typeof items[number]) => a.s.datasetId === b.s.datasetId
      && (a.sp === null || b.sp === null || (a.sp.chrom === b.sp.chrom && a.sp.start < b.sp.end && b.sp.start < a.sp.end));
    for (let i = 0; i < items.length; i++) for (let k = i + 1; k < items.length; k++) if (touches(items[i], items[k])) parent[root(i)] = root(k);
    const best = new Map<number, Extract<PanelReadState, { hidden: number }>>();
    items.forEach((it, i) => { const r = root(i); if ((best.get(r)?.hidden ?? -1) < it.s.hidden) best.set(r, it.s); });
    const groups = [...best.values()].map(b => ({ best: b }));
    const of = groups.map(g => g.best).sort((a, b) => b.hidden - a.hidden);
    if (!of.length) return undefined;
    const hidden = of.reduce((n, s) => n + s.hidden, 0);
    const labels = [...new Map(of.map(s => [s.datasetId, s.label])).values()];
    return labels.length === 1 ? { ...of[0], hidden } : { ...of[0], hidden, label: `${labels.length} datasets (${labels.join(', ')})` };
  };
  const few = pick('few');
  if (few) return few.hidden >= minHidden ? { to: 'zero', datasetId: few.datasetId, label: few.label, hidden: few.hidden } : null;
  const uncalled = pick('uncalled')!;
  return uncalled.hidden >= minHidden ? { to: 'all', datasetId: uncalled.datasetId, label: uncalled.label, hidden: uncalled.hidden } : null;
}

const states = new Map<string, PanelReadState>();
let scheduled = false;

function decide(): void {
  scheduled = false;
  const d = autoRelaxDecision([...states.values()], useBrowserStore.getState().minFootprintsAutoRelaxMin ?? AUTO_RELAX_MIN_HIDDEN);
  if (!d) return;
  const notice = { datasetId: d.datasetId, label: d.label, hidden: d.hidden };
  const st = useBrowserStore.getState();
  if (d.to === 'zero') st.relaxDefaultMinFootprints(notice);
  else st.relaxToAllReadsMinFootprints(notice);
}

/** A read panel reports its state (by its panel key); the relax decides once the reports settle. */
export function reportPanelReadState(panelKey: string, state: PanelReadState): void {
  states.set(panelKey, state);
  if (!scheduled) { scheduled = true; queueMicrotask(decide); }
}

/** The panel left the view: it no longer counts. */
export function clearPanelReadState(panelKey: string): void {
  states.delete(panelKey);
  if (!scheduled) { scheduled = true; queueMicrotask(decide); }
}

/** Tests: forget every panel. */
export function resetPanelReadStates(): void { states.clear(); scheduled = false; }
