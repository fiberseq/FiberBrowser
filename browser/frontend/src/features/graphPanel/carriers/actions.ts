/**
 * Carrier actions on a graph insertion (3.2 graph-panel interactions): select carriers / non-carriers in every panel
 * of each dataset (graph host, members, pop-outs, native panels), keep only them (a read filter with its own source,
 * cleared without touching other filters), split each dataset into peer panels by carrier status, and the notebook's
 * `graph_carriers` operations (BrowserClient.select_carriers / filter_carriers / split_by_carrier / set_graph_quant).
 * Every read set comes from /api/graph/carriers, the endpoint the Python client reads too.
 */
import { useBrowserStore } from '../../../stores/browserStore';
import type { PanelConfig } from '../../../types';
import { openSplitPanels, splitRows, type SplitGrouping } from '../../../utils/splitPanels';
import type { GraphSelection } from '../inspection';
import { fetchCarriers, graphCohort, type CarrierStatus, type CarriersResponse, type GraphFeatureRef } from './api';
import { requestOptions } from './store';
import { routeGraphQuant } from './quantRoute';
import { requestGuard, STALE } from '../../../utils/featureClustering';

export const CARRIER_FILTER_TARGET = 'graph-carriers';
export const STATUS_WORDS: Record<CarrierStatus, string> = { carrier: 'carriers', 'non-carrier': 'non-carriers', 'not covering': 'not covering' };
const STATUS_COLOURS: Record<CarrierStatus, string> = { carrier: '#b45309', 'non-carrier': '#475569', 'not covering': '#9ca3af' };

/** The insertion a graph selection names (null: not an insertion, or no target boundary). */
export function featureRefFromSelection(sel: GraphSelection | null | undefined): GraphFeatureRef | null {
  if (!sel || sel.what !== 'insertion' || !sel.target || sel.target.end !== sel.target.start || !sel.targetBinding) return null;
  const bp = Math.max(0, ...sel.alleles.map(a => a.bp));
  return { registrationId: sel.registrationId, revisions: { ...sel.revisions }, target: sel.targetBinding, contig: sel.contig,
    position: sel.target.start, bp };
}

export const featureLabel = (ref: GraphFeatureRef, zygosity?: string) =>
  `Insertion${ref.bp ? ` ${ref.bp.toLocaleString('en-US')} bp` : ''} · ${ref.contig}:${ref.position.toLocaleString('en-US')}${zygosity ? ` · ${zygosity}` : ''}`;

/** Read ids per dataset and haplotype for the given statuses. */
export type CarrierReadMap = Record<string, Record<string, string[]>>;

export function readsByStatus(res: Pick<CarriersResponse, 'reads'> & { observations?: Array<{ dataset: string }> },
  which: readonly CarrierStatus[]): CarrierReadMap {
  // Every evaluated dataset is listed (its observations, even with no rows), with no reads when none match: "keep
  // only carriers" then empties its panels and a replace selection clears them, instead of leaving them as they were.
  const out: CarrierReadMap = {};
  for (const ob of res.observations ?? []) out[ob.dataset] ??= {};
  for (const r of res.reads) {
    const ds = (out[r.dataset] ??= {});
    if (which.includes(r.status)) (ds[r.hap ?? ''] ??= []).push(r.id);
  }
  return out;
}

const keyOf = (p: PanelConfig) => p.stateKey ?? p.datasetId ?? p.id;

/** Each dataset panel's ids: the dataset's whole set in every panel of it. A selection in a graph is one molecule set
 * across its members (selectionSync mirrors it by QNAME), so a haplotype panel gets the same names and simply draws
 * the ones on its path (a heterozygous insertion's carriers are all on the carrier path). */
export function panelReadIds(panels: readonly PanelConfig[], reads: CarrierReadMap): Array<{ key: string; ids: Set<string> }> {
  const out: Array<{ key: string; ids: Set<string> }> = [];
  for (const p of panels) {
    if (p.contentType !== 'dataset' || !p.datasetId || !(p.datasetId in reads)) continue;
    out.push({ key: keyOf(p), ids: new Set(Object.values(reads[p.datasetId]).flat()) });
  }
  return out;
}

export function applySelection(reads: CarrierReadMap, mode: 'replace' | 'add' = 'replace'): number {
  const s = useBrowserStore.getState();
  let n = 0;
  for (const { key, ids } of panelReadIds(s.panels, reads)) {
    const next = mode === 'add' ? new Set([...(s.selectedReadIds[key] ?? []), ...ids]) : ids;
    s.setReadSelection(key, next);
    n += ids.size;
  }
  return n;
}

/** Filters a carrier filter replaced, to put back when it is cleared. */
const previous = new Map<string, { ids: Set<string> | null; source: unknown }>();

export function applyFilter(reads: CarrierReadMap, label: string): number {
  const s = useBrowserStore.getState();
  let n = 0;
  for (const { key, ids } of panelReadIds(s.panels, reads)) {
    if (!previous.has(key) && s.readFilterSources?.[key]?.target !== CARRIER_FILTER_TARGET) {
      previous.set(key, { ids: s.filteredReadIds[key] ?? null, source: s.readFilterSources?.[key] ?? null });
    }
    s.setFilteredReadIds(key, ids, { target: CARRIER_FILTER_TARGET, label });
    n += ids.size;
  }
  return n;
}

/** A filter owned by its caller (the card's link back): the panels' filters before it, to put back exactly. */
export type FilterSnapshot = Record<string, { ids: Set<string> | null; source: unknown }>;

export function applyOwnedFilter(reads: CarrierReadMap, label: string, prev?: FilterSnapshot): FilterSnapshot {
  const s = useBrowserStore.getState();
  const out: FilterSnapshot = { ...(prev ?? {}) };
  for (const { key, ids } of panelReadIds(s.panels, reads)) {
    if (!(key in out)) out[key] = { ids: s.filteredReadIds[key] ?? null, source: s.readFilterSources?.[key] ?? null };
    s.setFilteredReadIds(key, ids, { target: CARRIER_FILTER_TARGET, label });
  }
  return out;
}

/** Put back the filters a caller owned: only on panels still showing its filter (`label`); a filter set since by
 * another control stays. */
export function restoreFilters(prev: FilterSnapshot, label?: string): void {
  const s = useBrowserStore.getState();
  for (const [key, p] of Object.entries(prev)) {
    const now = s.readFilterSources?.[key];
    if (label !== undefined && (now?.target !== CARRIER_FILTER_TARGET || now.label !== label)) continue;
    s.setFilteredReadIds(key, p.ids, p.source as never);
  }
}

/** Clear the carrier filter only (a filter another control set since stays). */
export function clearCarrierFilter(): void {
  const s = useBrowserStore.getState();
  for (const [key, src] of Object.entries(s.readFilterSources ?? {})) {
    if (src?.target !== CARRIER_FILTER_TARGET) continue;
    const prev = previous.get(key);
    s.setFilteredReadIds(key, prev?.ids ?? null, (prev?.source ?? null) as never);
  }
  previous.clear();
}

/** Split each dataset's panel into peer panels by carrier status (ordinary split panels, frozen read names). A graph
 * host stays shown; a lifted dataset's copies show the haplotype their reads are on. */
export function splitByCarrier(reads: CarrierReadMap, which: readonly CarrierStatus[], byStatus: Record<string, CarrierReadMap>, title: string): string | null {
  const s = useBrowserStore.getState();
  const errors: string[] = [];
  for (const ds of Object.keys(reads)) {
    const panels = s.panels.filter(p => p.contentType === 'dataset' && p.datasetId === ds && !p.readSubset);
    const source = panels.find(p => p.viewMode === 'graph') ?? panels.find(p => !p.collapsed) ?? panels[0];
    if (!source) continue;
    // Only statuses with reads in this dataset (a homozygous feature: carriers alone, no empty non-carrier panel).
    const groups = which.filter(st => Object.values(byStatus[st]?.[ds] ?? {}).some(ids => ids.length)).map(st => {
      const ids = Object.values(byStatus[st][ds]).flat();
      return { key: st, label: `${title} · ${STATUS_WORDS[st]}`, count: ids.length, colour: STATUS_COLOURS[st],
        kind: 'group' as const, ids: { [ds]: ids } };
    });
    if (!groups.length) continue;
    const grouping: SplitGrouping = { title, rule: { kind: 'frozen' }, groups, labelsComplete: true };
    const rows = splitRows(grouping, groups.length).map(r => ({ ...r, checked: true }));
    const wasShown = !source.collapsed;
    // The host stays shown and each copy shows the haplotype its reads are on, inside the split's own undo step.
    const res = openSplitPanels(grouping, rows, [source], undefined, (panels, groupId) => panels.map(p => {
      if (p.id === source.id && wasShown && source.viewMode === 'graph') return { ...p, collapsed: false, collapsedBySplitGroup: undefined };
      if (p.readSubset?.groupId !== groupId) return p;
      const status = p.readSubset.rule.groupKeys?.[0] as CarrierStatus | undefined;
      const haps = status ? Object.keys(byStatus[status]?.[ds] ?? {}).filter(h => h) : [];
      // One haplotype: the copy shows it; several (a homozygous feature's carriers): every haplotype, pooled.
      if (!p.liftHap) return p;
      if (haps.length === 1) return { ...p, liftHap: haps[0] };
      if (haps.length > 1) { const { liftHap: _h, ...rest } = p; return rest as PanelConfig; }
      return p;
    }));
    if ('error' in res) errors.push(res.error);
  }
  return errors.length ? errors.join(' ') : null;
}

export type CarrierAction = 'select' | 'add' | 'select-non' | 'filter' | 'filter-non' | 'clear' | 'split';

/** Run a menu or inspector action on an insertion (returns a message for the user, or null). */
export async function runCarrierAction(action: CarrierAction, ref: GraphFeatureRef): Promise<string | null> {
  if (action === 'clear') { clearCarrierFilter(); return null; }
  const st = useBrowserStore.getState();
  // (Keep only carriers replaces the panel's subset, so it reads every shown read but the hidden ones; Select and Split
  // read the displayed reads, a panel's Keep only included: Codex audit 63 G6 #2)
  const replacesSubset = action === 'filter' || action === 'filter-non';
  // An answer computed under other read filters, Hide read, session, request options or read cohort is not applied
  // (merge audit 63 Codex r1 #15). Not the view or the undo pointer: the request reads neither (a selection step moving
  // the pointer while it ran left the Variants Carriers split never applied).
  const inputsNow = () => {
    const b = useBrowserStore.getState();
    const c = graphCohort(ref.contig, b);
    return JSON.stringify([requestOptions(b.graphQuant.settings, b.spanningOnly), replacesSubset ? c.hidden_reads ?? null : c]);
  };
  const current = requestGuard('graph-carriers', { view: false, inputs: inputsNow });
  const res = await fetchCarriers(ref, requestOptions(st.graphQuant.settings, st.spanningOnly), undefined, undefined, replacesSubset ? 'hidden' : 'displayed');
  if (!current()) return STALE;
  const label = featureLabel({ ...ref, bp: res.feature.bp });
  const non = action === 'select-non' || action === 'filter-non';
  const which: CarrierStatus[] = non ? ['non-carrier'] : ['carrier'];
  const reads = readsByStatus(res, which);
  if (action === 'select' || action === 'add' || action === 'select-non') {
    applySelection(reads, action === 'add' ? 'add' : 'replace');
  } else if (action === 'filter' || action === 'filter-non') {
    applyFilter(reads, `${label}: ${STATUS_WORDS[which[0]]}`);
  } else if (action === 'split') {
    const all: CarrierStatus[] = ['carrier', 'non-carrier'];
    const byStatus = Object.fromEntries(all.map(x => [x, readsByStatus(res, [x])]));
    const err = splitByCarrier(readsByStatus(res, all), all, byStatus, `${res.feature.bp.toLocaleString('en-US')} bp insertion`);
    return err ?? res.notes[0] ?? null;
  }
  if (!Object.values(reads).some(byHap => Object.values(byHap).some(ids => ids.length))) {
    return res.notes[0] ?? `No ${STATUS_WORDS[which[0]]} cover this insertion here.`;
  }
  return null;
}

// ── The notebook's operations (jupyterParityBridge) ──────────────────────────

const STATUSES: readonly CarrierStatus[] = ['carrier', 'non-carrier', 'not covering'];

export function applyGraphCarriersUpdate(raw: unknown): void {
  if (!raw || typeof raw !== 'object') return;
  const u = raw as Record<string, any>;
  const s = useBrowserStore.getState();
  const which = (Array.isArray(u.which) ? u.which : []).filter((w: unknown): w is CarrierStatus => STATUSES.includes(w as CarrierStatus));
  const reads: CarrierReadMap = u.reads && typeof u.reads === 'object' ? u.reads : {};
  const label = typeof u.label === 'string' ? u.label : typeof u.feature === 'string' ? u.feature : 'graph insertion';
  if (u.op === 'select') applySelection(reads, u.mode === 'add' ? 'add' : 'replace');
  else if (u.op === 'filter') applyFilter(reads, `${label}: ${which.map(w => STATUS_WORDS[w]).join(', ')}`);
  else if (u.op === 'clear') clearCarrierFilter();
  else if (u.op === 'split') {
    // The client sends one status set; split it per status from the carrier table it sent (statuses in `which`).
    const byStatus: Record<string, CarrierReadMap> = {};
    if (u.by_status && typeof u.by_status === 'object') Object.assign(byStatus, u.by_status);
    else if (which.length === 1) byStatus[which[0]] = reads;
    splitByCarrier(reads, which.filter(w => byStatus[w]), byStatus, label);
  } else if (u.op === 'settings') {
    if (u.settings && typeof u.settings === 'object') s.setGraphQuantSettings?.(u.settings);
    if (u.open === false) s.openGraphQuant?.(null);
    else if (u.open === true && typeof u.feature === 'string' && typeof u.registration_id === 'string' && u.revisions) {
      const m = /^ins:([^:]+):(\d+)-(\d+)/.exec(u.feature);
      const host = s.panels.find(p => p.viewMode === 'graph');
      if (m && host) {
        const ref: GraphFeatureRef = { registrationId: u.registration_id, revisions: u.revisions, target: m[1],
          contig: typeof u.contig === 'string' ? u.contig : s.chrom, position: Number(m[3]), id: u.feature,
          ...(typeof u.bp === 'number' ? { bp: u.bp } : {}) };
        const open = { panelId: host.id, ref, label: featureLabel(ref) };
        s.openGraphQuant?.(open);
        routeGraphQuant(open);
      }
    }
  }
}

/** The card's settings and open feature, as the notebook reads them back (get_graph_quant). */
export function graphQuantSnapshot(): Record<string, unknown> {
  const g = useBrowserStore.getState().graphQuant;
  if (!g) return {};
  return { settings: { ...g.settings }, spec: { ...g.spec }, open: g.open ? { panel_id: g.open.panelId, feature: g.open.ref.id ?? null,
    target: g.open.ref.target, position: g.open.ref.position, label: g.open.label } : null };
}
