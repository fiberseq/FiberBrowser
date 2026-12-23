/**
 * The 3.2.0 Variants layout, kept for one release (3.2.x) as an escape hatch, as `?hub_workspace=0` is for the hub.
 *
 * In 3.2.1 one Variants panel holds Find · Inspect · Genotype · Compare; the Insertion lens and Graph view tiles are
 * gone (the lens is Variants › Inspect › Reads; the graph view opens from ⌘K and Inspect). With the classic layout on,
 * the app is laid out as 3.2.0 was: the Variants panel with its SNPs / Combinations / SVs tabs, the Insertion lens
 * panel and its tile, and the Graph view tile.
 *
 * Turning it on: `?variants_classic=1` in the URL (remembered on this origin, so a reload keeps it), or Settings ›
 * Read Display › Classic Variants layout. `?variants_classic=0` or the setting turns it back off. The URL wins over the
 * stored choice; with neither, it is off. It is independent of the hub workspace flag (plots/hubWorkspaceFlag).
 */
import { create } from 'zustand';

/** The escape hatch's stored choice on this origin: 'on' while the classic layout is on. */
export const VARIANTS_CLASSIC_KEY = 'fiberbrowser_variants_classic';

const parse = (v: unknown): boolean | null => {
  const t = String(v ?? '').trim().toLowerCase();
  return t === '1' || t === 'true' || t === 'on' ? true : t === '0' || t === 'false' || t === 'off' ? false : null;
};

export function variantsClassicUrlOverride(search: string | null | undefined): boolean | null {
  if (!search) return null;
  try { return parse(new URLSearchParams(search).get('variants_classic')); } catch { return null; }
}

function storedOn(): boolean {
  try { return localStorage.getItem(VARIANTS_CLASSIC_KEY) === 'on'; } catch { return false; }
}

function remember(on: boolean): void {
  try {
    if (on) localStorage.setItem(VARIANTS_CLASSIC_KEY, 'on');
    else localStorage.removeItem(VARIANTS_CLASSIC_KEY);
  } catch { /* private mode: this page only */ }
}

/** The flag at start-up: the URL (remembered), then this origin's stored choice, then off. */
export function initialVariantsClassic(search = typeof window !== 'undefined' ? window.location.search : ''): boolean {
  const url = variantsClassicUrlOverride(search);
  if (url !== null) { remember(url); return url; }
  return storedOn();
}

interface FlagState { classic: boolean }
export const useVariantsClassicStore = create<FlagState>(() => ({ classic: initialVariantsClassic() }));

export const variantsClassic = (): boolean => useVariantsClassicStore.getState().classic;
export const useVariantsClassic = (): boolean => useVariantsClassicStore(s => s.classic);

type Listener = (on: boolean) => void;
const listeners = new Set<Listener>();
/** Called when the flag changes. */
export function onVariantsClassic(l: Listener): () => void { listeners.add(l); return () => { listeners.delete(l); }; }

/** Turn the classic layout on or off; `remember` keeps the choice on this origin. */
export function setVariantsClassic(on: boolean, rememberChoice = true): void {
  if (rememberChoice) remember(on);
  if (useVariantsClassicStore.getState().classic === on) return;
  useVariantsClassicStore.setState({ classic: on });
  listeners.forEach(l => l(on));
}
