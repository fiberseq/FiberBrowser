/**
 * Where Quantify lives in 3.2 (the 3.1.2 port): the Quantify window panel holds the windows ("+ Window" beside the
 * bounds, no second add button) and the Metaprofile section; the hub's Compare › Quantify shows the same Metaprofile
 * section and links to the panel, from the full-window hub back to the browser.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./QuantifyCard', async importOriginal => ({
  ...(await importOriginal<typeof import('./QuantifyCard')>()),
  QuantifyCard: () => null,
}));

import { useBrowserStore } from '../../stores/browserStore';
import { useWorkspaceStore } from '../plots/workspace';
import { registerWindowQuant } from './register';
import { QUANT_PANEL } from './panel';
import { WindowQuantPanel } from './WindowQuantPanel';
import { QuantifyHubTab } from '../hub/compareTabBodies';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

let root: Root | null = null;
let box: HTMLDivElement;
const q = (id: string) => box.querySelector(`[data-testid="${id}"]`) as HTMLElement | null;

beforeAll(() => { registerWindowQuant(); });
beforeEach(() => {
  box = document.createElement('div');
  document.body.appendChild(box);
  useWorkspaceStore.setState({ view: 'browser' });
  useBrowserStore.setState({
    datasets: [{ id: 'A', label: 'A' }], panels: [{ id: 'pA', contentType: 'dataset', datasetId: 'A', stateKey: 'A' }],
    selectedDatasets: new Set(['pA']), chrom: 'chr1', start: 1000, end: 3000, quantSelecting: false,
    windowQuant: { ...useBrowserStore.getState().windowQuant, window: null, windows: [], activeWindowId: null, openIn: null,
      axis: { mode: 'relative', anchor: 'centre' } },
  } as never);
});
afterEach(() => { act(() => root?.unmount()); root = null; box.remove(); });

describe('the Quantify window panel', () => {
  it('"+ Window" sits beside the bounds: it adds a window and arms Select window; the list has no second add button', () => {
    root = createRoot(box);
    act(() => root!.render(<WindowQuantPanel width={640} />));
    const add = q('quant-host-window-bar-add-window');
    expect(add?.textContent).toBe('+ Window');
    expect(box.querySelectorAll('[data-testid="quant-window-add"]')).toHaveLength(0);
    act(() => add!.click());
    const first = useBrowserStore.getState().windowQuant.windows;
    expect(first).toHaveLength(1);
    // Its span set (a drag or typed bounds), a second "+ Window" adds a second window.
    act(() => useBrowserStore.getState().updateQuantWindow(first[0].id, { chrom: 'chr1', from: 1200, to: 1400 }));
    act(() => add!.click());
    expect(useBrowserStore.getState().windowQuant.windows).toHaveLength(2);
    expect(useBrowserStore.getState().quantSelecting).toBe(true);
    expect(q('quant-panel-relative-axis')).not.toBeNull();
  });
});

describe("the hub's Compare › Quantify", () => {
  it('shows the panel\'s Metaprofile section (same store) and names the windows', () => {
    useBrowserStore.getState().addQuantWindow();
    root = createRoot(box);
    act(() => root!.render(<QuantifyHubTab width={900} />));
    const relative = q('hub-quant-relative-axis') as HTMLInputElement;
    expect(relative).not.toBeNull();
    expect(relative.checked).toBe(true);
    act(() => relative.click());
    expect(useBrowserStore.getState().windowQuant.axis.ruler).toBe(false);
    expect(q('hub-quant-windows')?.getAttribute('data-count')).toBe('1');
    // The windows themselves are set in the panel, not here.
    expect(q('quant-host-window-bar-add-window')).toBeNull();
  });

  it('its link opens the Quantify window panel and shows the browser (from the full-window hub)', () => {
    useWorkspaceStore.setState({ view: 'hub' });
    root = createRoot(box);
    act(() => root!.render(<QuantifyHubTab width={900} />));
    act(() => q('hub-quant-open-panel')!.click());
    expect(useWorkspaceStore.getState().view).toBe('browser');
    expect(useBrowserStore.getState().panels.some(p => p.contentType === QUANT_PANEL)).toBe(true);
    expect(useBrowserStore.getState().windowQuant.openIn).toBe('track');
  });
});
