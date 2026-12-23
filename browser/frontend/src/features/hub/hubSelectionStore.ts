/**
 * The hub's view of the one selection (HUB_32 P2), on the browser store: `hubSelection(s)` derives it from
 * `selectedFeatures` (memoised on the array, so selectors and `===` checks stay stable), `setHubSelection` writes
 * it back, and the mirror keeps `featureHub.selected` equal to it for code that reads the field.
 */
import { useBrowserStore, type BrowserState } from '../../stores/browserStore';
import type { HubSelected } from './hubState';
import { entryKey, hubSelectionOf } from './selectionModel';

/** The hub selection: the hub entries `selectedFeatures` stands for (same array while the selection is unchanged). */
export function hubSelection(s: Pick<BrowserState, 'selectedFeatures'> = useBrowserStore.getState()): HubSelected[] {
  return hubSelectionOf(s.selectedFeatures);
}

/** Make the hub selection `entries` (written to `selectedFeatures`: refs that stand for no hub hit stay). */
export function setHubSelection(entries: HubSelected[] | ((current: HubSelected[]) => HubSelected[])): void {
  const s = useBrowserStore.getState();
  const next = typeof entries === 'function' ? entries(hubSelection(s)) : entries;
  s.setFeatureHub({ selected: next });
}

/** A click on a hit: alone (a second click on the only selected hit clears), or added / removed (shift, ⌘). */
export function clickHubEntry(entry: HubSelected, additive: boolean, same: (h: HubSelected) => boolean = h => entryKey(h) === entryKey(entry)): void {
  setHubSelection(cur => {
    const has = cur.some(same);
    if (!additive) return has && cur.length === 1 ? [] : [entry];
    return has ? cur.filter(h => !same(h)) : [...cur, entry];
  });
}

let installed = false;
/** Keep `featureHub.selected` equal to the derived view (called once at registration). */
export function installHubSelectionMirror(): void {
  if (installed) return;
  installed = true;
  const sync = (s: BrowserState) => {
    if (!s.featureHub) return;
    const view = hubSelection(s);
    if (s.featureHub.selected !== view) useBrowserStore.setState({ featureHub: { ...s.featureHub, selected: view } });
  };
  useBrowserStore.subscribe(sync);
  sync(useBrowserStore.getState());
}
