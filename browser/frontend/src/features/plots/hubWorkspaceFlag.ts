/**
 * The full-window Feature hub workspace is on in 3.2 (it was the experimental "Feature hub workspace" in 3.1). This
 * module is now only the escape hatch, kept for one release (3.2.x) and removed in 3.3: with it off the app is laid
 * out as in 3.1 (no Hub in the workspace toggle, no H, Footprints / NFRs / Nucleosomes as rail panels, no session
 * migration into the hub).
 *
 * Turning it off: `?hub_workspace=0` in the URL (remembered on this origin, so a reload keeps it), or Settings › Read
 * Display › Feature hub workspace. `?hub_workspace=1` or the setting turns it back on. The URL wins over the stored
 * choice; with neither, it is on. The 3.1 experimental setting's stored value (`fiberbrowser_experimental_hub_workspace`)
 * is ignored, so a 3.1 tester who turned the experiment off still starts 3.2 with the hub.
 */
import { create } from 'zustand';

/** The escape hatch's stored choice on this origin: 'off' while the hub workspace is turned off. */
export const HUB_WORKSPACE_OFF_KEY = 'fiberbrowser_hub_workspace_off';
/** The 3.1 experimental setting's key; ignored since 3.2 (kept so tests and tools can name it). */
export const LEGACY_HUB_WORKSPACE_KEY = 'fiberbrowser_experimental_hub_workspace';

const parse = (v: unknown): boolean | null => {
  const t = String(v ?? '').trim().toLowerCase();
  return t === '1' || t === 'true' || t === 'on' ? true : t === '0' || t === 'false' || t === 'off' ? false : null;
};

export function hubWorkspaceUrlOverride(search: string | null | undefined): boolean | null {
  if (!search) return null;
  try { return parse(new URLSearchParams(search).get('hub_workspace')); } catch { return null; }
}

function storedOff(): boolean {
  try { return localStorage.getItem(HUB_WORKSPACE_OFF_KEY) === 'off'; } catch { return false; }
}

function remember(on: boolean): void {
  try {
    if (on) localStorage.removeItem(HUB_WORKSPACE_OFF_KEY);
    else localStorage.setItem(HUB_WORKSPACE_OFF_KEY, 'off');
  } catch { /* private mode: this page only */ }
}

/** The flag at start-up: the URL (remembered), then this origin's escape-hatch choice, then on. */
export function initialHubWorkspaceFlag(search = typeof window !== 'undefined' ? window.location.search : ''): boolean {
  const url = hubWorkspaceUrlOverride(search);
  if (url !== null) { remember(url); return url; }
  return !storedOff();
}

interface FlagState { enabled: boolean }
export const useHubWorkspaceFlagStore = create<FlagState>(() => ({ enabled: initialHubWorkspaceFlag() }));

export const hubWorkspaceEnabled = (): boolean => useHubWorkspaceFlagStore.getState().enabled;
export const useHubWorkspaceEnabled = (): boolean => useHubWorkspaceFlagStore(s => s.enabled);

type Listener = (on: boolean) => void;
const listeners = new Set<Listener>();
/** Called when the flag changes (the workspace store leaves the hub when it turns off). */
export function onHubWorkspaceFlag(l: Listener): () => void { listeners.add(l); return () => { listeners.delete(l); }; }

/** Turn the hub workspace on or off (the escape hatch); `remember` keeps the choice on this origin. */
export function setHubWorkspaceEnabled(on: boolean, rememberChoice = true): void {
  if (rememberChoice) remember(on);
  if (useHubWorkspaceFlagStore.getState().enabled === on) return;
  useHubWorkspaceFlagStore.setState({ enabled: on });
  listeners.forEach(l => l(on));
}
