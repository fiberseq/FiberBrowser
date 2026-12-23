/** Clusters › Differences → the hub's Differential (owner default Q4): shown with the hub workspace flag on only; opens the
 *  tab grouped by cluster, preset to the two picked clusters. */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeAll, describe, expect, it } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { useWorkspaceStore } from '../plots/workspace';
import { registerFeatureHub } from './register';
import { clusterDiffPreset, HubDifferentialLink } from './HubDifferentialLink';
import { normalizeHubCompare } from './hubCompare';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
beforeAll(() => registerFeatureHub());
afterEach(() => { setHubWorkspaceEnabled(false, false); useWorkspaceStore.setState({ view: 'browser' }); });

describe('Clusters › Differences links to the hub Differential', () => {
  it('presets the two picked clusters (else the tab picks its own pair)', () => {
    expect(clusterDiffPreset(['ds1'], new Set([3, 1]))).toEqual({ groupBy: 'cluster', compareAB: ['ds1|1', 'ds1|3'] });
    expect(clusterDiffPreset(['ds1'], [1, 2, 3]).compareAB).toBeNull();
    expect(clusterDiffPreset([], [1, 2]).compareAB).toBeNull();
  });

  it('hidden with the flag off; on, a click opens the Differential tab grouped by cluster with the picked pair', async () => {
    useBrowserStore.setState({ hubCompare: normalizeHubCompare(null) } as never);
    const host = document.createElement('div');
    const root = createRoot(host);
    setHubWorkspaceEnabled(false, false);
    await act(async () => root.render(<HubDifferentialLink pickKeys={['ds1']} picked={[0, 2]} />));
    expect(host.querySelector('[data-testid="differences-open-hub"]')).toBeNull();
    setHubWorkspaceEnabled(true, false);
    await act(async () => root.render(<HubDifferentialLink pickKeys={['ds1']} picked={[0, 2]} />));
    const btn = host.querySelector<HTMLButtonElement>('[data-testid="differences-open-hub"]')!;
    expect(btn).toBeTruthy();
    await act(async () => { btn.click(); });
    expect(useWorkspaceStore.getState().view).toBe('hub');
    expect(useBrowserStore.getState().featureHub.ui.tab).toBe('differential');
    expect(useBrowserStore.getState().hubCompare.diff).toMatchObject({ type: 'differential', groupBy: 'cluster', compareAB: ['ds1|0', 'ds1|2'] });
    act(() => root.unmount());
  });
});
