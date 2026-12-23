import { datasetDisplayScopes, type DisplayScopeState } from '../../utils/panelDisplayScope';
/**
 * The one selection from Python (HUB_32 P2): BrowserClient.select_classes / clear_feature_selection send
 * `feature_selection` through /api/jupyter/settings (applied here, from jupyterParityBridge.applyParitySettings);
 * get_feature_selection reads `hub.selection` back (selectionSnapshot, in jupyterParityBridge.hubSnapshot).
 */
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import { featureHasStates, featureHere, type FeatureRef } from '../../stores/featureStore';
import { sameChrom } from '../../utils/chromAliases';
import { addClasses, clearClasses, onlyClasses, providerSetsNow, removeClasses } from '../classSelect/actions';
import { CLASS_SELECT_DEFAULTS, classColumns } from '../classSelect/model';
import { explicitReadFilterQuery } from '../../utils/signalFilters';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { hitSelectionEntry, type HubSelected } from './hubState';
import { scanSets, useHubData } from './hubData';
import { hubSelection } from './hubSelectionStore';
import { entryRefs, rememberEntries } from './selectionModel';
import type { FeatureHit, FeatureSet } from './types';

type Item = Record<string, unknown>;
const str = (v: unknown) => (typeof v === 'string' ? v : '');
const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : undefined);

/** Hub hits the last update could not find among the hub's sets. */
let unresolved = 0;

/** The sets a hub hit can come from: open scans, the hub's live provider sets, and the providers for this view. */
function knownSets(): FeatureSet[] {
  const data = useHubData.getState();
  const scans = scanSets(data.scans).map(s => ({ ...s, source: { kind: 'inline' as const, hits: data.hits[s.setId]?.hits ?? [] } }));
  return [...scans, ...data.providers, ...providerSetsNow()];
}

function hitFromItem(item: Item, set: FeatureSet): FeatureHit | null {
  const hitId = str(item.hit_id) || str(item.hitId);
  const listed = set.source.kind === 'inline' ? set.source.hits.find(h => h.hitId === hitId || h.idAliases?.includes(hitId)) : undefined;
  if (listed) return listed;
  const start = num(item.start), end = num(item.end), chrom = str(item.chrom);
  if (!chrom || start === undefined || end === undefined) return null;
  return { hitId, setId: set.setId, typeId: str(item.type_id) || str(item.typeId) || set.typeId, frame: set.frame, chrom, start, end,
    anchor: num(item.anchor) ?? Math.floor((start + end) / 2), scores: (item.scores as FeatureHit['scores']) ?? {},
    ...(str(item.label) ? { label: str(item.label) } : {}), ...(item.stateSpec && typeof item.stateSpec === 'object' ? { stateSpec: item.stateSpec as Record<string, unknown> } : {}),
    ...(Array.isArray(item.legacyRefs) ? { legacyRefs: item.legacyRefs as FeatureRef[] } : {}) } as FeatureHit;
}

/** A Python item as refs: a feature ref as it is, a hub hit through its set (null: not found). */
function refsOf(item: Item, sets: () => FeatureSet[]): FeatureRef[] | null {
  const setId = str(item.set_id) || str(item.setId);
  if (setId && (str(item.hit_id) || str(item.hitId)) && !item.kind) {
    const set = sets().find(s => s.setId === setId);
    const hit = set ? hitFromItem(item, set) : null;
    if (!set || !hit) return null;
    const entry: HubSelected = hitSelectionEntry(set, hit);
    rememberEntries([entry]);
    return entryRefs(entry);
  }
  const ref: Record<string, unknown> = { kind: item.kind, source: item.source, id: item.id };
  for (const [from, to] of [['dataset_id', 'datasetId'], ['datasetId', 'datasetId'], ['hub_hit', 'hubHit'], ['hubHit', 'hubHit'],
    ['chrom', 'chrom'], ['start', 'start'], ['end', 'end'], ['label', 'label'], ['colour', 'colour']] as const) {
    if (item[from] !== undefined && item[from] !== null) ref[to] = item[from];
  }
  return [ref as unknown as FeatureRef];
}

/** Apply a notebook's `feature_selection`: {mode, refs} or {ops: [{mode, refs}, ...]} (the server's merged summary).
 * Each change is an undo step, as a right-click selection is. */
export function applyFeatureSelectionUpdate(raw: unknown): void {
  if (!raw || typeof raw !== 'object') return;
  const r = raw as { mode?: unknown; refs?: unknown; ops?: unknown };
  const ops = Array.isArray(r.ops) ? r.ops as Array<{ mode?: unknown; refs?: unknown }> : [r];
  let cache: FeatureSet[] | null = null;
  const sets = () => (cache ??= knownSets());
  unresolved = 0;
  for (const op of ops) {
    const items = (Array.isArray(op.refs) ? op.refs : []).filter((x): x is Item => Boolean(x) && typeof x === 'object').slice(0, 500);
    const refs: FeatureRef[] = [];
    for (const item of items) {
      const got = refsOf(item, sets);
      if (got) refs.push(...got); else unresolved++;
    }
    const mode = op.mode === 'add' || op.mode === 'remove' ? op.mode : 'replace';
    if (mode === 'add') addClasses(refs);
    else if (mode === 'remove') removeClasses(refs);
    else if (refs.length) onlyClasses(refs);
    else if (!items.length) clearClasses();
  }
}

const snakeRef = (f: FeatureRef) => ({ kind: f.kind, source: f.source, id: f.id, ...(f.datasetId ? { dataset_id: f.datasetId } : {}),
  ...(f.chrom ? { chrom: f.chrom } : {}), ...(f.start != null ? { start: f.start } : {}), ...(f.end != null ? { end: f.end } : {}),
  ...(f.label ? { label: f.label } : {}), ...(f.notHere ? { not_here: f.notHere } : {}), ...(f.hubHit ? { hub_hit: f.hubHit } : {}) });

/** {dataset: read ids hidden with Hide read in any of its panels}. */
export function hiddenReadsByDataset(s: Pick<BrowserState, 'panels' | 'datasets'>): Record<string, string[]> {
  const excluded = useReadActionsStore.getState().excludedReadIds;
  const datasetOf = new Map<string, string>();
  for (const d of s.datasets ?? []) datasetOf.set(d.id, d.id);
  for (const p of (s.panels ?? []) as Array<{ stateKey?: string | null; datasetId?: string | null; id: string }>) {
    if (p.datasetId) datasetOf.set(p.stateKey ?? p.datasetId, p.datasetId);
  }
  const out: Record<string, string[]> = {};
  for (const [key, ids] of Object.entries(excluded)) {
    const ds = datasetOf.get(key);
    if (!ds || !ids?.size) continue;
    out[ds] = [...new Set([...(out[ds] ?? []), ...ids])].sort();
  }
  return out;
}

/** {dataset: the reads its panels show} for datasets whose every panel restricts its reads (Keep only, a focused
 * cluster, a notebook filter, a split); a dataset with an unrestricted panel is absent (every read). Hide read is
 * hiddenReadsByDataset's (3.1.4 merge Codex #7). */
export function restrictedReadsByDataset(s: BrowserState, datasetIds?: string[]): Record<string, string[]> {
  const keysByDataset: Record<string, string[]> = {};
  for (const p of s.panels ?? []) {
    if (p.contentType !== 'dataset' || !p.datasetId || (datasetIds && !datasetIds.includes(p.datasetId))) continue;
    (keysByDataset[p.datasetId] ??= []).push(p.stateKey ?? p.datasetId);
  }
  for (const k of Object.keys(keysByDataset)) keysByDataset[k] = [...new Set(keysByDataset[k])];
  return datasetDisplayScopes(s as unknown as DisplayScopeState, {}, keysByDataset).readIds;
}

/** The selection as get_feature_selection() reads it. */
export function selectionSnapshot(s: BrowserState = useBrowserStore.getState()): Record<string, unknown> {
  const all = s.selectedFeatures ?? [];
  const here = all.filter(f => featureHere(f, s.chrom, sameChrom));
  const stateless = all.filter(f => !featureHasStates(f));
  const params = (s as BrowserState & { classSelectParams?: typeof CLASS_SELECT_DEFAULTS }).classSelectParams ?? CLASS_SELECT_DEFAULTS;
  return {
    refs: all.map(snakeRef),
    classes: classColumns(here).map(c => ({ short: c.short, label: c.label, kind: c.kind, type_id: c.typeId, refs: c.refs.map(snakeRef) })),
    hits: hubSelection(s).map(h => ({ set_id: h.setId, hit_id: h.hitId, type_id: h.typeId, label: h.label ?? null, chrom: h.chrom,
      start: h.start, end: h.end, has_states: h.hasStates !== false })),
    not_here: classColumns(all.filter(f => featureHasStates(f) && !here.includes(f))).length,
    not_combinable: classColumns(stateless).length,
    peaks: s.selectedPeaks?.size ?? 0,
    unresolved,
    // Quantify by selection's inputs beyond the refs (BrowserClient.quantify(comparison='selection') replays with them):
    // the class selection's parameters and the read settings the states requests carry.
    params: { max_k: params.maxK, not_covered: params.notCovered },
    // Every read filter explicit, defaults included (explicitReadFilterQuery: Max gap, duplicates, quality...): the
    // notebook's own policy never fills a filter the browser left at its default (merge audit 63 Codex r1 #12, r2 #13).
    states_query: Object.fromEntries(new URLSearchParams(explicitReadFilterQuery().slice(1))),
    // With Spanning reads only, the view the browser's states requests carry (api/features.ts spanningView).
    ...(s.spanningOnly && s.chrom ? { states_view: { chrom: s.chrom, start: Math.floor(s.start), end: Math.ceil(s.end) } } : {}),
    // Reads hidden with Hide read, per dataset (any of its panels): Quantify by selection leaves them out
    // (selectionSource.ts withoutHiddenReads; the Python twin's without_hidden_reads).
    hidden_reads: hiddenReadsByDataset(s),
  };
}
