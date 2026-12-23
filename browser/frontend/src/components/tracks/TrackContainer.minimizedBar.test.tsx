import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import '../../plugins/builtinPanels';
import { useBrowserStore } from '../../stores/browserStore';
import { usePanelLauncherStore } from '../../stores/panelLauncherStore';
import { useMinimizedBarStore } from '../../stores/minimizedBarStore';
import { TrackContainer } from './TrackContainer';

vi.mock('./SubTrackDispatch', () => ({
  useSubTrackDispatch: () => ({
    calcFixedHeight: () => 88,
    renderSubTrack: (track: { type: string }, _index: number, panel: { id: string }) => <div key={track.type} data-testid={`reads-${panel.id}`} />,
  }),
}));

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

const ds = (id: string, collapsed = false) => ({ id: `p-${id}`, contentType: 'dataset', datasetId: id, collapsed, subTracks: [{ type: 'reads', visible: true }], layoutRow: 0 });

/** The order of the panel rows and the bar in the container (data-panel-id of each row's panels, or "BAR"). */
function order(host: HTMLElement): string[] {
  const out: string[] = [];
  host.querySelectorAll('[data-panel-id], [data-analysis-panel-id], [data-testid="minimized-bar"]').forEach(el => {
    out.push(el.getAttribute('data-testid') === 'minimized-bar' ? 'BAR' : (el.getAttribute('data-panel-id') ?? el.getAttribute('data-analysis-panel-id'))!);
  });
  return out;
}

for (const mode of ['rail', 'strip'] as const) {
  it(`the bar sits below the dataset rows and above the analysis rows, or above the datasets by the setting (${mode})`, () => {
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({ width: 1200, height: 800, top: 0, left: 0, right: 1200, bottom: 800 } as DOMRect);
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(800);
    usePanelLauncherStore.setState({ mode });
    useMinimizedBarStore.setState({ position: 'below-datasets', notice: null, pulse: 0 });
    useBrowserStore.setState({
      datasets: [{ id: 'a', label: 'Sample A', color: '#2563eb' }, { id: 'b', label: 'Sample B', color: '#dc2626' }, { id: 'c', label: 'Sample C', color: '#16a34a' }],
      panels: [ds('a', true), ds('b'), ds('c'),
        { id: 'p-hist', contentType: 'history', datasetId: null, collapsed: false, subTracks: [], layoutRow: 1 }],
      chrom: 'chr1', start: 100, end: 500, peakRules: [], peaksByRule: {}, analysisStripCollapsed: false,
      selectedDatasets: new Set(), fullViewPanelId: null, exportInProgress: false, collapsedRows: new Set(),
    } as never);
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    try {
      act(() => root.render(<TrackContainer />));
      expect(order(host)).toEqual(['p-b', 'p-c', 'BAR', 'p-hist']);
      expect(host.querySelector('[data-testid="minimized-label-p-a"]')).not.toBeNull();
      act(() => useMinimizedBarStore.getState().setPosition('above-datasets'));
      expect(order(host)).toEqual(['BAR', 'p-b', 'p-c', 'p-hist']);
      // Nothing minimized: no bar.
      act(() => useBrowserStore.getState().setPanelCollapsed('p-a', false, { quiet: true }));
      expect(host.querySelector('[data-testid="minimized-bar"]')).toBeNull();
      // The old places are gone: no restore buttons in the strip, no tray.
      act(() => useBrowserStore.getState().setPanelCollapsed('p-a', true, { quiet: true }));
      expect(host.querySelectorAll('[data-panel-restore-id="p-a"]')).toHaveLength(1);
    } finally {
      act(() => root.unmount()); host.remove();
      localStorage.clear();
    }
  });
}
