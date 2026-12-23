/**
 * Sessions and snapshots from before the one Variants panel (3.2.1, design §5.1).
 *
 * A pure function over a saved frontend record (a session's `frontend`, a history snapshot's `state`, a crash-recovery
 * snapshot), as the hub's Find-tab migration is (hub/hubMigration.ts): it sees the panels, the full view, the panel
 * selection and the graph and difference state together, which a per-panel migration cannot.
 *
 * 1. The 3.0 split runs first: a 3.0 Variants panel that held the lens as its last tab becomes a Variants panel and a
 *    lens panel ({@link split30VariantsLens}, also registered as a panel migration for 3.2.0's own order).
 * 2. Every `insertion-lens` panel is merged into the one `variants` panel: its insertion (`insertionLens`) and Identify
 *    result (`insertionIdentify`) move over, and `variants.focus` is the lens's insertion.
 *    - The panel shown: the session's focused one (its full view) if it is one of them; else the right-most open one
 *      that holds something (a minimized panel or an empty lens decides nothing unless nothing else does).
 *    - The merged panel takes its place; its tab is that panel's (lens → Inspect › Reads; SNPs / SVs → Find with that
 *      kind; Combinations → Genotype). The other panels' tabs get a dot (`variants.dots`); their state is kept.
 * 3. Graph and differences (sessions from before 3.2.1 only): an open graph Quantify card → Variants › Compare on that
 *    insertion (`variants.compare.graph`, `focus`); an inspected graph selection → Inspect › Graph; an inspected
 *    difference → Inspect › Evidence. The floating hosts keep their own state as it was (they are still the hosts until
 *    the docked ones replace them). When no merged panel decides the tab, the first of these does (Compare, then
 *    Graph, then Evidence); the rest get dots.
 * 4. A merged state is stamped `variantsLayout: 'tabs'` (as every 3.2.1 save is): loading it again changes nothing.
 *
 * Not under the classic layout (`?variants_classic=1`, contract §6): that is 3.2.0's own layout. The hub workspace flag
 * does not change any of this.
 *
 * For 3.2.0 readers ({@link legacyVariantsPanelsForSave}, `sessionLegacyPanels`): a save whose Variants panel holds an
 * insertion also carries it as a minimized `insertion-lens` panel (marked `variantsLegacy`), so 3.2.0 shows the lens.
 * A 3.2.1 reload merges it back; it decides no tab and adds no dot, and the Variants panel's own state wins.
 */
import { variantsClassic } from './variantsClassicFlag';
import { policyOf, variantsPlace, VARIANTS_PANEL, VARIANTS_TABS, type InspectView, type FindKind, type VariantRef, type VariantsTab } from './variantsState';
import { normalizeEvidencePolicy, variantKey } from './variantIdentity';
import { svFeatureRef } from './svFeatures';
import { isGraphSelection, type GraphSelection } from '../graphPanel/inspection';
import { normalizeGraphQuant, type GraphQuantOpen } from '../graphPanel/carriers/store';
import { hubFindParams } from '../hub/findParams';
import { useBrowserStore } from '../../stores/browserStore';
import { movePanelMemory } from '../panelMemory';

type Rec = Record<string, unknown>;
type Panel = Rec & { id: string; contentType: string };

export const INSERTION_LENS_PANEL = 'insertion-lens';
/** The lens panel a 3.2.1 save writes for 3.2.0 readers. */
export const VARIANTS_LEGACY_MARK = 'variantsLegacy';
/** The saved state's Variants layout: 'tabs' (3.2.1), 'classic' (3.2.1 under `?variants_classic=1`), absent (older). */
export const VARIANTS_LAYOUT_KEY = 'variantsLayout';
export type VariantsLayout = 'tabs' | 'classic';

const isPanel = (p: unknown): p is Panel => Boolean(p && typeof p === 'object' && typeof (p as Panel).id === 'string' && typeof (p as Panel).contentType === 'string');
const isRec = (v: unknown): v is Rec => Boolean(v && typeof v === 'object' && !Array.isArray(v));

// ------------------------------------------------------------------------------------------------ 3.0 split

/** Fields that make a Variants panel's state a 3.2.1 one (V1's guard: never split such a panel again). */
function is321Variants(v: Rec | undefined): boolean {
  return Boolean(v && ((VARIANTS_TABS as string[]).includes(v.tab as string) || v.inspect != null || v.findKind != null
    || v.policy != null || v.focus != null));
}

/**
 * 3.0 development builds kept the lens as the Variants panel's last tab: such a panel's lens and Identify results go to
 * a lens panel of their own, its SNP state stays with Variants. The panel it was showing keeps its id (the full view and
 * the selection refer to it); the other one is added minimized, with an id of its own. A 3.2.1 Variants panel (which
 * hosts the lens) is left alone. Null: nothing to split.
 */
export function split30VariantsLens(panel: Panel): Panel | Panel[] | null {
  if (panel.contentType !== VARIANTS_PANEL) return null;
  const { insertionLens, insertionIdentify, variants, ...rest } = panel as Panel & {
    insertionLens?: unknown; insertionIdentify?: unknown; variants?: { tab?: string } & Rec;
  };
  if (insertionLens == null && insertionIdentify == null) return null;
  if (is321Variants(variants)) return null;
  const onLens = variants?.tab === 'lens' || (!variants?.tab && insertionLens != null);
  const lens = { ...rest, contentType: INSERTION_LENS_PANEL,
    ...(insertionLens != null ? { insertionLens } : {}), ...(insertionIdentify != null ? { insertionIdentify } : {}) } as Panel;
  const { tab, ...variantsState } = variants ?? {};
  const hasVariants = Object.keys(variantsState).length > 0;
  // The SNP-side tab it showed stays (3.2.0 dropped it and fell back to its first tab, SNPs; 3.2.1's Find opens on All,
  // so without it a 3.0 panel on SNPs would land on All). 'lens' went to the lens panel.
  const ownTab = typeof tab === 'string' && tab !== 'lens' ? tab : 'snps';
  const snps = { ...rest, contentType: VARIANTS_PANEL, ...(hasVariants ? { variants: { ...variantsState, tab: ownTab } } : {}) } as Panel;
  if (onLens) return hasVariants ? [lens, { ...snps, id: `${String(panel.id)}-variants`, collapsed: true }] : lens;
  return [snps, { ...lens, id: `${String(panel.id)}-lens`, collapsed: true }];
}

// ------------------------------------------------------------------------------------------------ places

/** Where a migrated piece of state lands in the panel. */
interface Place { tab: VariantsTab; findKind?: FindKind; view?: InspectView; focus?: VariantRef }

/** A lens insertion (not a click position still to resolve). */
const lensTarget = (v: unknown): Rec | null => (isRec(v) && v.seek !== true && typeof v.datasetId === 'string' && typeof v.chrom === 'string' ? v : null);

/** The lens target as the Variants focus: an SV ref of the insertion (a target without its cluster names none). */
export function lensTargetFocus(v: unknown): VariantRef | undefined {
  const t = lensTarget(v);
  if (!t || typeof t.ref !== 'number' || typeof t.len !== 'number') return undefined;
  const sv = { t: 'I' as const, ref: t.ref, len: t.len };
  let ref: VariantRef;
  try {
    ref = svFeatureRef(sv, t.datasetId as string, t.chrom as string);
  } catch {
    // (Its name reads the page's Identify results: one in an older shape names it plainly.)
    ref = { kind: 'sv', source: t.datasetId as string, id: `I:${t.ref}:${t.len}`, datasetId: t.datasetId as string, chrom: t.chrom as string,
      start: t.ref, end: t.ref + 1, label: `INS ${t.len}`, colour: '#7c3aed' };
  }
  return { ...ref, variantKey: variantKey(t.chrom as string, 'ins', t.ref, null, t.len) };
}

const holdsLens = (p: Panel) => p.insertionLens != null || p.insertionIdentify != null;
const holdsVariants = (p: Panel) => isRec(p.variants) && Object.keys(p.variants).length > 0;
const holds = (p: Panel) => holdsLens(p) || holdsVariants(p);

/** The tab a panel showed: a lens panel → Inspect (Reads; Sequence when it holds only an Identify result). */
function placeOfPanel(p: Panel): Place {
  if (p.contentType === INSERTION_LENS_PANEL) {
    const view: InspectView = lensTarget(p.insertionLens) || p.insertionIdentify == null ? 'reads' : 'sequence';
    return { tab: 'inspect', view, focus: lensTargetFocus(p.insertionLens) };
  }
  const place = variantsPlace((isRec(p.variants) ? p.variants : {}) as never);
  return { tab: place.tab, ...(place.tab === 'find' ? { findKind: place.findKind } : {}), ...(place.tab === 'inspect' ? { view: place.view } : {}) };
}

/**
 * A graph feature (the Quantify card's insertion) as a variant ref. Provisional for V4/V6: the card names the server's
 * feature (ins:<target>:<lo>-<hi>:<digest>), not the layout locus the hub's bubble hits carry, so its id is the feature id.
 */
export function graphOpenRef(open: GraphQuantOpen): VariantRef {
  const r = open.ref;
  return { kind: 'graph-bubble' as VariantRef['kind'], source: `browser:graph:${r.registrationId}`, id: r.id ?? `ins:${r.target}:${r.position}`, chrom: r.contig,
    start: r.position, end: r.position, label: open.label, variantKey: variantKey(r.contig, 'ins', r.position, null, r.bp ?? null) };
}

/** A graph selection as a variant ref (its layout locus; an insertion is an empty span at its boundary). */
export function graphSelectionRef(sel: GraphSelection): VariantRef | undefined {
  if (!sel.target) return undefined;
  const bp = Math.max(0, ...sel.alleles.map(a => a.bp));
  const ins = sel.target.start === sel.target.end;
  // The hub's identity of this bubble (graphPanel/hubProvider: set per registration, revisions and target; hit per locus).
  const setId = `browser:graph:${sel.registrationId}:${JSON.stringify(sel.revisions)}:${sel.targetBinding}`;
  return { kind: 'graph-bubble' as VariantRef['kind'], source: setId, id: `${setId}:${sel.locusKey}`, chrom: sel.contig,
    start: sel.target.start, end: sel.target.end, label: `${ins ? 'Insertion' : 'Graph bubble'} ${sel.contig}:${(sel.target.start + 1).toLocaleString()}`,
    variantKey: variantKey(sel.contig, ins ? 'ins' : 'rep', sel.target.start, sel.target.end, ins ? bp : sel.target.end - sel.target.start) };
}

/** An inspected live-lift difference as a variant ref. */
export function differenceRef(sel: Rec): VariantRef | undefined {
  const d = sel.difference as Rec | undefined;
  if (!d || typeof d.id !== 'string' || typeof sel.datasetId !== 'string' || typeof sel.chrom !== 'string'
    || !Number.isFinite(d.t_start) || !Number.isFinite(d.t_end)) return undefined;
  const start = d.t_start as number, end = d.t_end as number;
  const kind = d.kind === 'insertion' ? 'ins' : d.kind === 'deletion' ? 'del' : d.kind;
  const length = Number.isFinite(d.alt_bp) && Number.isFinite(d.ref_bp) ? Math.abs((d.alt_bp as number) - (d.ref_bp as number)) : null;
  // The hub's identity of this difference (liveLift/hubProvider: set per dataset, hit = the difference id).
  return { kind: 'var-diff' as VariantRef['kind'], source: `browser:diff:${sel.datasetId}`, id: d.id, datasetId: sel.datasetId, chrom: sel.chrom, start, end,
    label: `${typeof d.hap_label === 'string' ? `${d.hap_label} ` : ''}${String(d.kind ?? 'difference')} ${sel.chrom}:${(start + 1).toLocaleString()}`,
    variantKey: variantKey(sel.chrom, kind, start, end, length) };
}

/** The floating surfaces a pre-3.2.1 state had open, as places (Compare, then Graph, then Evidence), and Compare's state. */
function floatingPlaces(state: Rec): { places: Place[]; compare?: Rec } {
  const places: Place[] = [];
  let compare: Rec | undefined;
  const quant = isRec(state.graphQuant) ? normalizeGraphQuant(state.graphQuant).open : null;
  if (quant) {
    places.push({ tab: 'compare', focus: graphOpenRef(quant) });
    compare = { graph: quant };
  }
  if (isGraphSelection(state.graphSelection) && state.graphInspect === true) {
    places.push({ tab: 'inspect', view: 'graph', focus: graphSelectionRef(state.graphSelection) });
  }
  const diff = isRec(state.differencesSession) ? state.differencesSession.selectionSnapshot : null;
  if (isRec(diff) && diff.inspect === true) {
    const focus = differenceRef(diff);
    if (focus) places.push({ tab: 'inspect', view: 'evidence', focus });
  }
  return { places, ...(compare ? { compare } : {}) };
}

/** Layout fields a new Variants panel takes from the panel whose place it takes (everything but identity and content). */
function layoutOf(p: Panel): Rec {
  const { id: _i, contentType: _c, variants: _v, insertionLens: _l, insertionIdentify: _d, [VARIANTS_LEGACY_MARK]: _m, ...rest } = p;
  return rest;
}

/** The fields that place a panel in the layout (besides its order in the list). */
const PLACEMENT = ['layoutRow', 'layoutColumn', 'heightFraction', 'widthFraction', 'dock'] as const;

function freshId(base: string, used: Set<string>): string {
  let id = base;
  for (let n = 2; used.has(id); n++) id = `${base}-${n}`;
  return id;
}

// ------------------------------------------------------------------------------------------------ migration

export interface VariantsMigrationResult<T> { state: T; changed: boolean }

/**
 * Migrate one saved state (session frontend or snapshot). With nothing to migrate the same object comes back.
 * `historySnapshots` (a session's undo history) are migrated too.
 */
export function migrateVariantsState<T extends Rec>(state: T): VariantsMigrationResult<T> {
  if (!isRec(state)) return { state, changed: false };
  let out: Rec = state;
  let changed = false;
  const old = out[VARIANTS_LAYOUT_KEY] !== 'tabs';

  const before: unknown[] = Array.isArray(out.panels) ? out.panels : [];
  // 1. The 3.0 split, first.
  let split = false;
  // The panels a split made, and the id of the panel they came from (the merged panel takes it back).
  const origin = new Map<unknown, string>();
  const panels = before.flatMap(p => {
    if (!isPanel(p)) return [p];
    const r = split30VariantsLens(p);
    if (r == null) return [p];
    split = true;
    const made = Array.isArray(r) ? r : [r];
    for (const m of made) origin.set(m, p.id);
    return made;
  });
  const parts = panels.filter((p): p is Panel => isPanel(p) && (p.contentType === VARIANTS_PANEL || p.contentType === INSERTION_LENS_PANEL));
  const lensPanels = parts.filter(p => p.contentType === INSERTION_LENS_PANEL);
  const floating = old && Array.isArray(out.panels) ? floatingPlaces(out) : { places: [] as Place[] };

  if (split || lensPanels.length || floating.places.length) {
    changed = true;
    const used = new Set(panels.filter(isPanel).map(p => p.id));
    const focusedId = typeof out.fullViewPanelId === 'string' ? out.fullViewPanelId : null;
    const live = parts.filter(p => p[VARIANTS_LEGACY_MARK] !== true);
    const focused = live.find(p => p.id === focusedId) ?? null;
    // The panel shown: focused; else the right-most open one holding something; else the right-most holding something;
    // else (all empty) the right-most open one.
    const rightmost = (xs: Panel[]) => xs[xs.length - 1] ?? null;
    const holding = live.filter(holds);
    const shown = focused ?? rightmost(holding.filter(p => !p.collapsed)) ?? rightmost(holding) ?? rightmost(live.filter(p => !p.collapsed));
    const variantsPanels = parts.filter(p => p.contentType === VARIANTS_PANEL);
    const base = (focused?.contentType === VARIANTS_PANEL ? focused : null)
      ?? variantsPanels.find(p => p[VARIANTS_LEGACY_MARK] !== true) ?? variantsPanels[0] ?? null;
    const at = shown ?? base ?? rightmost(live) ?? parts[0] ?? null;
    const id = (base && origin.get(base)) ?? base?.id ?? freshId('panel-variants', used);

    // The lens's state: the Variants panel's own (3.2.1); else the shown lens; else the right-most live lens holding
    // one; else a 3.2.0-reader copy.
    const lensFrom = (base && holdsLens(base) ? base : null)
      ?? (shown?.contentType === INSERTION_LENS_PANEL && holdsLens(shown) ? shown : null)
      ?? rightmost(lensPanels.filter(p => p[VARIANTS_LEGACY_MARK] !== true && holdsLens(p)))
      ?? rightmost(lensPanels.filter(holdsLens));
    const lensFields: Rec = lensFrom ? {
      ...(lensFrom.insertionLens != null ? { insertionLens: lensFrom.insertionLens } : {}),
      ...(lensFrom.insertionIdentify != null ? { insertionIdentify: lensFrom.insertionIdentify } : {}),
    } : {};

    // Places: the shown panel's, then (no focused panel) the floating ones first; the other live panels' that hold
    // something get dots.
    const panelPlaces = live.filter(p => p !== shown && holds(p)).map(placeOfPanel);
    const shownPlace = shown && (shown === focused || !floating.places.length) ? placeOfPanel(shown) : null;
    const ordered: Place[] = shownPlace ? [shownPlace, ...floating.places] : [...floating.places, ...(shown ? [placeOfPanel(shown)] : [])];
    const chosen = ordered[0] ?? (base ? placeOfPanel(base) : { tab: 'find' as VariantsTab });
    const others = [...ordered.slice(1), ...panelPlaces];

    // Nothing moves into the Variants panel (the other panels are empty lens panels): it stays exactly as it was (a
    // 3.2.0 tab value too); only the empty panels go.
    const untouched = base != null && !split && !floating.places.length && !panelPlaces.length && (shown == null || shown === base)
      && (lensFrom == null || lensFrom === base);
    const v: Rec = { ...(base && isRec(base.variants) ? base.variants : {}) };
    // The one evidence policy: the Variants panel's (or 3.2.0's boxes); else the lens's own boxes.
    const target = lensTarget(lensFields.insertionLens);
    const hasPolicy = v.policy != null || ['includePutative', 'includeConflicting', 'includeAmbiguous'].some(k => typeof v[k] === 'boolean');
    if (!hasPolicy && target && ['includePutative', 'includeConflicting', 'includeAmbiguous'].some(k => typeof target[k] === 'boolean')) {
      const policy = normalizeEvidencePolicy({ includePutative: target.includePutative, includeConflicting: target.includeConflicting,
        includeAmbiguous: target.includeAmbiguous } as never);
      Object.assign(v, { policy, includePutative: policy.includePutative, includeConflicting: policy.includeConflicting, includeAmbiguous: policy.includeAmbiguous });
    } else if (v.policy == null && hasPolicy) {
      v.policy = policyOf(v as never);
    }
    // The place shown, written in 3.2.1 values (a legacy tab beside the lens's fields would be split again).
    const own = variantsPlace(v as never);
    v.tab = chosen.tab;
    v.findKind = chosen.tab === 'find' ? chosen.findKind ?? own.findKind : (own.findKind ?? 'snps');
    const inspectView = chosen.tab === 'inspect' ? chosen.view : others.find(o => o.tab === 'inspect')?.view ?? (target ? 'reads' : undefined);
    if (inspectView) v.inspect = { view: inspectView };
    else if (!isRec(v.inspect)) delete v.inspect;
    const focus = chosen.focus ?? (isRec(v.focus) ? v.focus as unknown as VariantRef : undefined) ?? lensTargetFocus(lensFields.insertionLens) ?? others.find(o => o.focus)?.focus;
    if (focus) v.focus = focus;
    if (floating.compare) v.compare = { ...(isRec(v.compare) ? v.compare : {}), ...floating.compare };
    const dots = [...new Set([...(Array.isArray(v.dots) ? v.dots as VariantsTab[] : []), ...others.map(o => o.tab)])]
      .filter(t => t !== chosen.tab && (VARIANTS_TABS as string[]).includes(t));
    if (dots.length) v.dots = dots; else delete v.dots;

    const anyOpen = live.some(p => !p.collapsed) || (!parts.length && floating.places.length > 0);
    const merged: Panel = untouched ? base! : {
      ...(base ? layoutOf(base) : at ? layoutOf(at) : { datasetId: null, subTracks: [] }),
      id, contentType: VARIANTS_PANEL, ...lensFields, variants: v,
      collapsed: anyOpen ? false : Boolean(base?.collapsed ?? at?.collapsed),
    };
    // Where it sits is the shown panel's place: its row, column, share of the row and dock, not only its order.
    if (!untouched && at && at !== base) {
      for (const k of PLACEMENT) { if (at[k] === undefined) delete merged[k]; else merged[k] = at[k]; }
    }
    if (!untouched && merged.insertionLens == null) delete merged.insertionLens;
    if (!untouched && merged.insertionIdentify == null) delete merged.insertionIdentify;

    const gone = new Set(parts.map(p => p.id).filter(x => x !== id));
    const nextPanels: unknown[] = [];
    let placed = false;
    for (const p of panels) {
      if (isPanel(p) && (p === at || parts.includes(p))) {
        if (p === at) { nextPanels.push(merged); placed = true; }
        continue;
      }
      nextPanels.push(p);
    }
    if (!placed) nextPanels.push(merged);

    const remap = (ids: unknown[]) => [...new Set(ids.map(x => (typeof x === 'string' && gone.has(x) ? id : x)))];
    out = { ...out, panels: nextPanels, [VARIANTS_LAYOUT_KEY]: 'tabs' };
    if (focusedId && gone.has(focusedId)) out.fullViewPanelId = id;
    if (Array.isArray(out.selectedPanelIds)) out.selectedPanelIds = remap(out.selectedPanelIds);
    const sup = out.supplementalUiState;
    if (isRec(sup) && Array.isArray(sup.selectedPanelIds)) out.supplementalUiState = { ...sup, selectedPanelIds: remap(sup.selectedPanelIds) };
  }

  // A session's undo history.
  if (Array.isArray(out.historySnapshots)) {
    let any = false;
    const snaps = out.historySnapshots.map(raw => {
      const snap = raw as { state?: Rec };
      if (!isRec(snap?.state)) return raw;
      const r = migrateVariantsState(snap.state);
      if (!r.changed) return raw;
      any = true;
      return { ...snap, state: r.state };
    });
    if (any) { out = { ...out, historySnapshots: snaps }; changed = true; }
  }
  return { state: (changed ? out : state) as T, changed };
}

// ------------------------------------------------------------------------------------------------ 3.2.0 readers

/**
 * For FiberBrowser 3.2.0 readers: a saved state whose Variants panel holds an insertion (Inspect › Reads) also carries
 * it as a minimized `insertion-lens` panel right after it (marked {@link VARIANTS_LEGACY_MARK}); the Variants panel's
 * copy of the insertion and its Identify result move to that panel (3.2.0 would otherwise split them off again).
 */
export function legacyVariantsPanelsForSave<T extends Rec>(saved: T): T {
  if (!Array.isArray(saved.panels)) return saved;
  const panels = saved.panels as unknown[];
  if (panels.some(p => isPanel(p) && p.contentType === INSERTION_LENS_PANEL)) return saved;
  const at = panels.findIndex(p => isPanel(p) && p.contentType === VARIANTS_PANEL && lensTarget(p.insertionLens) != null);
  if (at < 0) return saved;
  const host = panels[at] as Panel;
  const { insertionLens, insertionIdentify, ...variants } = host;
  const used = new Set(panels.filter(isPanel).map(p => p.id));
  const lens: Panel = { ...layoutOf(host), id: freshId('panel-insertion-lens', used), contentType: INSERTION_LENS_PANEL, collapsed: true,
    insertionLens, ...(insertionIdentify != null ? { insertionIdentify } : {}), [VARIANTS_LEGACY_MARK]: true };
  return { ...saved, panels: [...panels.slice(0, at), variants, lens, ...panels.slice(at + 1)] };
}

// ------------------------------------------------------------------------------------------------ wiring

/** A restored session, snapshot or crash-recovery state, migrated unless the classic layout is on. */
export function migrateVariantsIfOn<T extends Rec>(state: T): T {
  if (variantsClassic() || !isRec(state)) return state;
  return migrateVariantsState(state).state;
}

/** A state being saved: stamped with its layout, and the lens panel for 3.2.0 readers (`sessionLegacyPanels`). */
export function legacyVariantsPanelsIfOn<T extends Rec>(saved: T): T {
  if (!isRec(saved)) return saved;
  const classic = variantsClassic();
  const stamped = (saved[VARIANTS_LAYOUT_KEY] ? saved : { ...saved, [VARIANTS_LAYOUT_KEY]: classic ? 'classic' : 'tabs' }) as T;
  if (classic || !hubFindParams().sessionLegacyPanels) return stamped;
  return legacyVariantsPanelsForSave(stamped);
}

/**
 * The classic layout turned off in this page: its open lens panel merges into Variants as a restored session's would
 * (the page's graph and difference state stay where they are), and the lens's remembered insertion moves over.
 */
export function mergeLivePanels(): boolean {
  const s = useBrowserStore.getState();
  const r = migrateVariantsState({ panels: s.panels, fullViewPanelId: s.fullViewPanelId, selectedPanelIds: [...s.selectedPanelIds],
    [VARIANTS_LAYOUT_KEY]: 'tabs' } as Rec);
  movePanelMemory(INSERTION_LENS_PANEL, VARIANTS_PANEL);
  if (!r.changed) return false;
  useBrowserStore.setState({ panels: r.state.panels as never, fullViewPanelId: (r.state.fullViewPanelId ?? null) as string | null,
    selectedPanelIds: new Set(r.state.selectedPanelIds as string[]) } as never);
  return true;
}
