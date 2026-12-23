/**
 * Opening the insertion lens and keeping what it shows on its PanelConfig
 * (``insertionLens``), so undo, autosave and session files carry it.
 *
 * 3.2.1: the lens is Variants › Inspect › Reads. Its state lives on the panel that hosts it: the Variants panel, or
 * (the classic layout, `?variants_classic=1`, and a session that still holds one) an Insertion lens panel of its own.
 */
import { datasetPanelView, targetPanelView } from '../../utils/panelScope';
import { panelReversed } from '../../hooks/usePanelDisplayStore';
import { useBrowserStore } from '../../stores/browserStore';
import { restorePanelFields } from '../panelMemory';
import { variantsClassic } from '../variants/variantsClassicFlag';
import { svFeatureRef } from '../variants/svFeatures';
import type { VariantRef } from '../variants/variantsState';
import type { InsertionLensTarget } from './insertionLensModel';

export const INSERTION_LENS_PANEL = 'insertion-lens';
export const VARIANTS_LENS_HOST = 'variants';

/** The panel type that holds a lens's state: Variants (Inspect › Reads), or a lens panel of its own. */
export type LensHost = typeof INSERTION_LENS_PANEL | typeof VARIANTS_LENS_HOST;

/** Where new lens openings go: Variants › Inspect, or (classic layout) the Insertion lens panel. */
export function lensHost(): LensHost {
  return variantsClassic() ? INSERTION_LENS_PANEL : VARIANTS_LENS_HOST;
}

/** A click position to resolve into the cluster nearest it (the panel does that). */
export interface InsertionLensSeek { genome?: string | null; reversed?: boolean; datasetId: string; chrom: string; pos: number; seek: true;
  /** The intent: a generation and the Variants focus when the seek was asked (Codex audit 63 G5 #19). A seek runs
   *  under that focus only: re-run after a remount or an option change, it never takes a newer focus as its own. */
  gen?: number; focusAt?: string }

let seekGen = 0;
/** The Variants lens host's focus, as a seek's intent records it. */
export function lensHostFocusKey(): string {
  return JSON.stringify(useBrowserStore.getState().panels.find(p => p.contentType === VARIANTS_LENS_HOST)?.variants?.focus ?? null);
}

/** Clear a seek that was superseded (its answer dropped), if it is still the lens's state. */
export function dropSeek(seek: InsertionLensSeek): void {
  useBrowserStore.setState(s => ({
    panels: s.panels.map(p => {
      const cur = p.insertionLens as InsertionLensState | undefined;
      return cur && isSeek(cur) && cur.gen === seek.gen && cur.pos === seek.pos && cur.datasetId === seek.datasetId ? { ...p, insertionLens: undefined } : p;
    }),
  }));
}

export type InsertionLensState = InsertionLensTarget | InsertionLensSeek;

export function isSeek(state: InsertionLensState | null | undefined): state is InsertionLensSeek {
  return Boolean(state && (state as InsertionLensSeek).seek);
}

export function setInsertionLensState(state: InsertionLensState | null, host: LensHost = lensHost()): void {
  useBrowserStore.setState(s => ({
    panels: s.panels.map(p => (p.contentType === host ? { ...p, insertionLens: state ?? undefined } : p)),
  }));
}

/** The lens target as the Variants focus (an SV ref of the insertion; a click position is no variant yet). */
export function lensFocus(state: InsertionLensState): VariantRef | undefined {
  if (isSeek(state) || state.ref == null || state.len == null) return undefined;
  return svFeatureRef({ t: 'I', ref: state.ref, len: state.len }, state.datasetId, state.chrom);
}

/**
 * The page's restore of the Variants panel's memory took the lens's insertion with it (its Reads view says "the last
 * insertion again", once).
 */
let lensRestored = false;
export function noteLensRestored(): void { lensRestored = true; }
export function takeLensRestored(): boolean { const was = lensRestored; lensRestored = false; return was; }

/** Open the lens on a cluster (a target) or at a clicked position (a seek). */
/** `focus`: the Variants focus the opener holds for this insertion (a Find row's ref: a replacement's span, its pooled
 *  rules and aliases; Codex audit 63 G5 #11), kept as the focus instead of a bare SV ref of the cluster. */
export function openInsertionLens(state: InsertionLensState, sourcePanelId?: string, focus?: VariantRef): void {
  const s = useBrowserStore.getState();
  const view = sourcePanelId ? targetPanelView(s, sourcePanelId) : datasetPanelView(s, state.datasetId);
  state = { ...state, genome: state.genome !== undefined ? state.genome : view.genome, reversed: panelReversed(s, view.panelId) };
  // (a seek's focus is recorded once its host is open: opening a closed Variants panel restores its remembered focus,
  // which is the focus the seek is asked under; Codex audit 63 G6 #17)
  if (isSeek(state)) state = { ...state, gen: ++seekGen };
  const host = lensHost();
  if (host === INSERTION_LENS_PANEL) {
    useBrowserStore.getState().openAnalysisPanel(INSERTION_LENS_PANEL);
    setInsertionLensState(isSeek(state) ? { ...state, focusAt: lensHostFocusKey() } : state, host);
    return;
  }
  openVariantsLens(state, 'reads', focus);
}

/** The rich focus each lens insertion was opened with or focused as (a replacement's span, its pooled rules and
 *  aliases): the remembered insertion is focused as that again, never as a bare SV ref (Codex audit 63 G9 #5). */
const richFocus = new Map<string, VariantRef>();
const focusKey = (f: { id?: string; datasetId?: string | null; chrom?: string | null }) => JSON.stringify([f.id ?? null, f.datasetId ?? null, f.chrom ?? null]);

/**
 * Variants › Inspect › Reads on this lens state (focus = the insertion). A closed Variants panel gets its remembered
 * scan and selection back first, so opening the lens never loses them.
 */
export function openVariantsLens(state: InsertionLensState | null, view: 'reads' | 'sequence' = 'reads', given?: VariantRef): void {
  const before = useBrowserStore.getState().panels.some(p => p.contentType === VARIANTS_LENS_HOST);
  useBrowserStore.getState().openAnalysisPanel(VARIANTS_LENS_HOST);
  const restored = !before && restorePanelFields(VARIANTS_LENS_HOST);
  // Opened with no insertion of its own (⌘K "Insertion lens", a link): the remembered one, said so once.
  const kept = useBrowserStore.getState().panels.find(p => p.contentType === VARIANTS_LENS_HOST)?.insertionLens;
  lensRestored = Boolean(restored && !state && kept && !isSeek(kept));
  if (state && isSeek(state)) state = { ...state, focusAt: lensHostFocusKey() };
  // (no insertion of its own: the remembered one is the focus, so the lens, bound to its focus, shows it; D-16)
  const bare = state ? lensFocus(state) : kept && !isSeek(kept) ? lensFocus(kept) : undefined;
  useBrowserStore.setState(s => ({
    panels: s.panels.map(p => {
      if (p.contentType !== VARIANTS_LENS_HOST) return p;
      // The same insertion focused already (a replacement's shape, a pooled hit, its aliases): kept, never replaced by
      // a bare SV ref (Codex audit 63 G4 #10).
      const current = (p.variants as { focus?: { id?: string; datasetId?: string | null; chrom?: string } } | undefined)?.focus;
      const same = bare && current && current.id === bare.id && current.datasetId === bare.datasetId && current.chrom === bare.chrom;
      const focus = given ?? (same ? current : bare ? richFocus.get(focusKey(bare)) ?? bare : undefined);
      if (bare && focus && focus !== bare) richFocus.set(focusKey(bare), focus as VariantRef);
      return {
        ...p,
        ...(state ? { insertionLens: state } : {}),
        variants: { ...(p.variants ?? {}), tab: 'inspect', inspect: { view }, ...(focus ? { focus } : {}) },
      } as typeof p;
    }),
  }));
}

export function useInsertionLensState(host: LensHost): InsertionLensState | null {
  return useBrowserStore(s => s.panels.find(p => p.contentType === host)?.insertionLens ?? null);
}
