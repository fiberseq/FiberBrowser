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
import { syncJupyterBrowserSettings } from '../../api/jupyter';
import { variantStatesConflictOptions, variantStatesPolicy, variantStatesSnpParams } from '../../api/variantStatesPolicy';
import { hitSelectionEntry, type HubSelected } from './hubState';
import { scanSets, useHubData } from './hubData';
import { hubSelection } from './hubSelectionStore';
import { entryRefs, rememberEntries } from './selectionModel';
import { replaceSnpTicks } from '../variants/snpSelectionSync';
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
    ['chrom', 'chrom'], ['start', 'start'], ['end', 'end'], ['label', 'label'], ['colour', 'colour'],
    // a replacement's geometry and a variant's identity survive the bridge (Codex audit 63 D-13)
    ['sv_shape', 'svShape'], ['svShape', 'svShape'], ['variant_key', 'variantKey'], ['variantKey', 'variantKey'],
    ['aliases', 'aliases'], ['pooled_hit', 'pooledHit'], ['pooledHit', 'pooledHit']] as const) {
    if (item[from] !== undefined && item[from] !== null) ref[to] = item[from];
  }
  return [ref as unknown as FeatureRef];
}

const VARIANT_ITEM_KINDS = new Set(['sv', 'var-snp', 'var-diff', 'graph-bubble']);
/** A notebook item naming a variant (select_variants): its kind, or its hub hit's variant type. */
function isVariantItem(x: Item): boolean {
  const hit = (x as { hub_hit?: { typeId?: unknown }; hubHit?: { typeId?: unknown } }).hub_hit ?? (x as { hubHit?: { typeId?: unknown } }).hubHit;
  // (or a hub hit of a variant set by its id: browser:sv, browser:snp:<ds>:<scan>, browser:diff:<ds>, Find's set)
  const set = String((x as { set_id?: unknown; setId?: unknown }).set_id ?? (x as { setId?: unknown }).setId ?? '');
  return VARIANT_ITEM_KINDS.has(String((x as { kind?: unknown }).kind)) || /^(var|graph)\./.test(String(hit?.typeId ?? ''))
    || /^browser:(sv|snp:|diff:|graph:|variants-find)/.test(set);
}

/** Apply a notebook's `feature_selection`: {mode, refs} or {ops: [{mode, refs}, ...]} (the server's merged summary).
 * Each change is an undo step, as a right-click selection is. */
export function applyFeatureSelectionUpdate(raw: unknown): void {
  if (!raw || typeof raw !== 'object') return;
  const r = raw as { mode?: unknown; refs?: unknown; ops?: unknown; op_id?: unknown };
  const ops = Array.isArray(r.ops) ? r.ops as Array<{ mode?: unknown; refs?: unknown; variants?: unknown }> : [r as { mode?: unknown; refs?: unknown; variants?: unknown }];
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
    // (a select_variants change says so, an empty one too: select_variants([]) clears the channel's ticks, G3 #20)
    const variants = op.variants === true || items.some(isVariantItem);
    if (mode === 'add') addClasses(refs);
    else if (mode === 'remove') removeClasses(refs);
    else if (refs.length) onlyClasses(refs);
    // A variant replacement none of whose refs resolve clears the selection: keeping the previous one would let
    // Genotype and Compare run on variants the notebook replaced (audit 63 D-25); `unresolved` says how many were
    // not found. Any other replacement that resolves nothing keeps the selection, as 3.2.0 (Codex m2 #14: a hub set
    // briefly unavailable must not clear a footprint-class selection).
    else if (!items.length || variants) clearClasses();
    // ... and a variant replacement is the SNP channel's ticks too (channel-only ticks included).
    if (mode === 'replace' && variants) replaceSnpTicks(refs);
  }
  if (typeof r.op_id === 'string' && r.op_id) {
    // What the tab did with the notebook's change (select_variants waits for it; Genotype refuses while it is
    // pending, audit 63 Codex m2 #13), reported now: a change that resolves nothing moves no selection to sync.
    lastOp = { op_id: r.op_id, selected: (useBrowserStore.getState().selectedFeatures ?? []).length, unresolved };
    // (the last few: two notebooks changing it before the first looks still find their own, G3 #20)
    recentOps = [...recentOps.filter(o => o.op_id !== r.op_id), lastOp].slice(-RECENT_OPS);
    void import('../../hooks/jupyterParityBridge').then(m => syncJupyterBrowserSettings({ hub: m.hubSnapshot() } as never)).catch(() => {});
  }
}

let lastOp: { op_id: string; selected: number; unresolved: number } | null = null;
const RECENT_OPS = 16;
let recentOps: Array<{ op_id: string; selected: number; unresolved: number }> = [];

const snakeRef = (f: FeatureRef) => ({ kind: f.kind, source: f.source, id: f.id, ...(f.datasetId ? { dataset_id: f.datasetId } : {}),
  ...(f.chrom ? { chrom: f.chrom } : {}), ...(f.start != null ? { start: f.start } : {}), ...(f.end != null ? { end: f.end } : {}),
  ...(f.label ? { label: f.label } : {}), ...(f.notHere ? { not_here: f.notHere } : {}), ...(f.hubHit ? { hub_hit: f.hubHit } : {}),
  // (a replacement's geometry and the variant's identity, as the tab keeps them: Codex audit 63 D-13)
  ...(variantExtras(f)) });

function variantExtras(f: FeatureRef): Record<string, unknown> {
  const v = f as FeatureRef & { svShape?: unknown; variantKey?: unknown; aliases?: unknown; pooledHit?: unknown };
  return { ...(v.svShape ? { sv_shape: v.svShape } : {}), ...(v.variantKey ? { variant_key: v.variantKey } : {}),
    ...(Array.isArray(v.aliases) && v.aliases.length ? { aliases: v.aliases } : {}),
    // (a pooled Find row's per-dataset rules: Python's Genotype reads each dataset by them too, G3 #3)
    ...(v.pooledHit ? { pooled_hit: v.pooledHit } : {}) };
}

/** {dataset: read ids hidden with Hide read in any of its panels}. */
import { hiddenReadsByDataset } from '../../utils/hiddenReads';
export { hiddenReadsByDataset };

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
    // the last notebook change this tab applied (BrowserClient.select_variants' acknowledgement)
    op: lastOp ? { ...lastOp } : null,
    ops: recentOps.map(o => ({ ...o })),
    // Quantify by selection's inputs beyond the refs (BrowserClient.quantify(comparison='selection') replays with them):
    // the class selection's parameters and the read settings the states requests carry.
    params: { max_k: params.maxK, not_covered: params.notCovered },
    // Every read filter explicit, defaults included (explicitReadFilterQuery: Max gap, duplicates, quality...): the
    // notebook's own policy never fills a filter the browser left at its default (merge audit 63 Codex r1 #12, r2 #13).
    states_query: Object.fromEntries(new URLSearchParams(explicitReadFilterQuery().slice(1))),
    // With Spanning reads only, the view the browser's states requests carry (api/features.ts spanningView).
    ...(s.spanningOnly && s.chrom ? { states_view: { chrom: s.chrom, start: Math.floor(s.start), end: Math.ceil(s.end) } } : {}),
    // The Variants evidence policy and SV conflict rules variant refs' states are read under (api/features.ts
    // withVariantPolicy; null under ?variants_classic=1): the replay puts them in the refs' stateSpec too.
    states_policy: variantStatesPolicy(),
    states_conflict_options: variantStatesConflictOptions() ?? null,
    // ... and the SNP read filters native SNP states read alleles with (Codex r2 HIGH 1)
    states_snp_params: variantStatesSnpParams() ?? null,
    // Reads hidden with Hide read, per dataset (any of its panels): Quantify by selection leaves them out
    // (selectionSource.ts withoutHiddenReads; the Python twin's without_hidden_reads).
    hidden_reads: hiddenReadsByDataset(s),
  };
}
