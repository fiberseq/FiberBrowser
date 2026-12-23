/**
 * The Find tabs' parameters (HUB_32 P4, owner questions 1 and 9), remembered on this origin (not in sessions):
 * - `hubFindShortcuts` (default off, owner answer Q1): with the hub workspace flag on, keep the Footprints, NFRs and
 *   Nucleosomes rail tiles as shortcuts that open the docked hub at their tab. Off: the tiles go (the hub's tab strip
 *   and ⌘K open them).
 * - `sessionLegacyPanels` (default on for 3.2, Q9): a saved session also carries a legacy panel entry for the active
 *   Find tab, so FiberBrowser 3.1.x opens that panel. Loading it again here merges it back into the hub.
 *
 * Overrides for development: `?hub_find_shortcuts=1`, `?session_legacy_panels=0` in the URL.
 */
import { create } from 'zustand';
import { useHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { useVariantsClassic } from '../variants/variantsClassicFlag';

export interface HubFindParams {
  hubFindShortcuts: boolean;
  sessionLegacyPanels: boolean;
}

export const HUB_FIND_DEFAULTS: HubFindParams = { hubFindShortcuts: false, sessionLegacyPanels: true };
const KEYS: Record<keyof HubFindParams, { storage: string; url: string }> = {
  hubFindShortcuts: { storage: 'fiberbrowser_hub_find_shortcuts', url: 'hub_find_shortcuts' },
  sessionLegacyPanels: { storage: 'fiberbrowser_session_legacy_panels', url: 'session_legacy_panels' },
};

const parse = (v: unknown): boolean | null => {
  const t = String(v ?? '').trim().toLowerCase();
  return t === '1' || t === 'true' || t === 'on' ? true : t === '0' || t === 'false' || t === 'off' ? false : null;
};

function initial(key: keyof HubFindParams): boolean {
  try {
    const url = typeof window !== 'undefined' ? parse(new URLSearchParams(window.location.search).get(KEYS[key].url)) : null;
    if (url != null) return url;
  } catch { /* no URL */ }
  try {
    const stored = parse(localStorage.getItem(KEYS[key].storage));
    if (stored != null) return stored;
  } catch { /* private mode */ }
  return HUB_FIND_DEFAULTS[key];
}

export const useHubFindParams = create<HubFindParams>(() => ({
  hubFindShortcuts: initial('hubFindShortcuts'),
  sessionLegacyPanels: initial('sessionLegacyPanels'),
}));

export const hubFindParams = (): HubFindParams => useHubFindParams.getState();

export function setHubFindParam(key: keyof HubFindParams, on: boolean, remember = true): void {
  if (remember) { try { localStorage.setItem(KEYS[key].storage, String(on)); } catch { /* private mode */ } }
  useHubFindParams.setState({ [key]: on } as Partial<HubFindParams>);
}

/** A key that changes when retired panels' rail tiles come or go (the hub flag, the shortcuts parameter, the classic
 * Variants layout's lens and graph view tiles): launcher lists that memoise depend on it. */
export function useRetiredFindTiles(): string {
  const flag = useHubWorkspaceEnabled();
  const shortcuts = useHubFindParams(s => s.hubFindShortcuts);
  const classicVariants = useVariantsClassic();
  return `${flag}:${shortcuts}:${classicVariants}`;
}
