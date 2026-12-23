/**
 * The Nucleosomes tab keeps every analysis mounted (the others hidden), as several open nucleosome panels did: each
 * registers its geometry set, so a restored selection or association run naming a non-active analysis resolves.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { EMPTY_HUB } from './hubState';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const mounted: string[] = [];
vi.mock('../nucleosomes/NucleosomePanel', () => ({
  NucleosomePanel: ({ panelId, host }: { panelId: string; host: string }) => { mounted.push(`${host}:${panelId}`); return <div data-testid="nuc-stub" data-id={panelId} />; },
  nucTabFor: (t: string | undefined) => t ?? 'geometries',
}));

describe('NucleosomesHubTab', () => {
  it('mounts every analysis, shows the active one, keeps the panel ids (legacy set ids)', async () => {
    const { NucleosomesHubTab } = await import('./findTabBodies');
    useBrowserStore.setState({ featureHub: { ...EMPTY_HUB, find: { nucleosomes: { active: 'panel-nucleosomes-2', analyses: [
      { id: 'panel-nucleosomes-1', label: 'Nucleosomes 1', config: {}, legacyPanelId: 'panel-nucleosomes-1' },
      { id: 'panel-nucleosomes-2', label: 'Nucleosomes 2', config: {}, legacyPanelId: 'panel-nucleosomes-2' }] } } } } as never);
    const host = document.createElement('div'); document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () => root.render(<NucleosomesHubTab host="hub" width={800} height={600} isFullView />));
    expect(new Set(mounted)).toEqual(new Set(['hub:panel-nucleosomes-1', 'hub:panel-nucleosomes-2']));
    const bodies = [...host.querySelectorAll<HTMLElement>('[data-testid="hub-nuc-analysis-body"]')];
    expect(bodies.map(b => [b.dataset.analysisId, b.hidden])).toEqual([['panel-nucleosomes-1', true], ['panel-nucleosomes-2', false]]);
    expect(host.querySelectorAll('[data-testid="nuc-stub"]')).toHaveLength(2);
    act(() => root.unmount()); host.remove();
  });
});
