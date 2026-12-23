/**
 * Quantify by selection: the groups and the measure loads are keyed by everything the selected classes' states depend
 * on (the refs as sent, including a hub hit's state spec; the class run's membership revision; the read settings the
 * request carries: quality and signal filters). A change to any of them asks again and replaces the groups; nothing
 * changed, the one request is reused.
 */
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { FeatureStates } from '../../api/features';

const api = vi.hoisted(() => ({ answer: { features: [], by_dataset: {} } as unknown, calls: 0 }));
vi.mock('../../api/features', async orig => ({ ...(await orig<typeof import('../../api/features')>()),
  getFeatureStates: vi.fn(async () => { api.calls++; return JSON.parse(JSON.stringify(api.answer)); }) }));

import { useBrowserStore } from '../../stores/browserStore';
import { useConsensusViewStore } from '../../stores/consensusViewStore';
import type { FeatureRef } from '../../stores/featureStore';
import { measureSources, type MeasureContext } from './measures';
import { clearSelectionStatesForTests, useSelectionGroups, type SelectionGroupsState } from './selectionSource';
import { SELECTION_SOURCE } from './selection';
import { selectionSnapshot } from '../hub/selectionParity';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { useReadActionsStore } from '../../stores/readActionsStore';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

const REF: FeatureRef = { kind: 'fp-class', source: 'runA', id: 'class_003', datasetId: 'dsA', chrom: 'chr1', start: 100, end: 140, label: 'Class 003' };
const states = (by: Record<string, string>): FeatureStates => ({
  features: [{ kind: 'fp-class', source: 'runA', id: 'class_003', dataset_id: 'dsA', datasets: ['dsA'], label: 'Class 003', span: [100, 140], members: {}, evaluated: {} }],
  by_dataset: { dsA: by },
});
const PANELS = [{ key: 'p1', datasetId: 'dsA', label: 'A' }];

let latest: SelectionGroupsState | null = null;
function Probe() { latest = useSelectionGroups(true, [], PANELS); return null; }

const flush = async () => { for (let i = 0; i < 4; i++) await act(async () => { await Promise.resolve(); }); };
const signature = () => measureSources().find(s => s.id === SELECTION_SOURCE)!.signature!({ state: useBrowserStore.getState() } as unknown as MeasureContext);

describe('Quantify by selection: groups and loads follow the states\' inputs', () => {
  let host: HTMLDivElement;
  let root: ReturnType<typeof createRoot>;
  beforeEach(() => {
    clearSelectionStatesForTests();
    api.calls = 0;
    api.answer = states({ r1: '1', r2: '0' });
    useBrowserStore.setState({ chrom: 'chr1', selectedFeatures: [REF] } as never);
    host = document.createElement('div');
    root = createRoot(host);
  });
  afterEach(() => { act(() => root.unmount()); });

  it('asks once while nothing changes; a settings, membership or state-spec change asks again and replaces the groups', async () => {
    await act(async () => root.render(<Probe />));
    await flush();
    expect(api.calls).toBe(1);
    expect(latest!.groups.map(g => g.id)).toEqual(['sel:1|dsA', 'sel:0|dsA']);
    const sig0 = latest!.signature, src0 = signature();

    // Nothing changed: the same request (and the same groups), even after the cache's time to live.
    const now = Date.now();
    const spy = vi.spyOn(Date, 'now').mockReturnValue(now + 60_000);
    await act(async () => root.render(<Probe />));
    await flush();
    spy.mockRestore();
    expect(api.calls).toBe(1);
    expect(latest!.signature).toBe(sig0);

    const step = async (change: () => void, answer: Record<string, string>) => {
      const calls = api.calls, sig = latest!.signature, src = signature();
      api.answer = states(answer);
      await act(async () => change());
      await flush();
      expect(api.calls).toBe(calls + 1);
      expect(latest!.signature).not.toBe(sig);
      expect(signature()).not.toBe(src);
      return latest!.groups.map(g => g.id);
    };
    // Quality filters (the server's read settings, once it confirms them).
    expect(await step(() => useConfirmedQualityFilters.setState(q => ({ key: 'q1', revision: q.revision + 1 })),
      { r1: '0', r2: '0' })).toEqual(['sel:0|dsA']);
    // The class run's membership (a catalog reload, a curation revision).
    expect(await step(() => useConsensusViewStore.setState({ catalogRevision: useConsensusViewStore.getState().catalogRevision + 1 }), { r1: '1', r2: '1' }))
      .toEqual(['sel:1|dsA']);
    // Signal filters / "all reads, including uncalled" (they ride on the request's URL).
    expect(await step(() => useBrowserStore.setState({ minFootprints: -1 } as never), { r1: '1', r2: '0' })).toEqual(['sel:1|dsA', 'sel:0|dsA']);
    // A hub hit's state spec (same feature key, another definition).
    const hubRef = { ...REF, hubHit: { setId: 'runA', hitId: 'class_003', typeId: 'fp.class', chrom: 'chr1', start: 100, end: 140, anchor: 120, hasStates: true, stateSpec: { kind: 'state-rule', digest: 'a' } } } as unknown as FeatureRef;
    await step(() => useBrowserStore.setState({ selectedFeatures: [hubRef] } as never), { r1: '0', r2: '0' });
    await step(() => useBrowserStore.setState({ selectedFeatures: [{ ...hubRef, hubHit: { ...hubRef.hubHit!, stateSpec: { kind: 'state-rule', digest: 'b' } } }] } as never), { r1: '1', r2: '0' });
    expect(src0).not.toBe(signature());
  });

  it('a quality edit is read under the server\'s confirmed settings: the confirmation (revision, refresh) asks again', async () => {
    await act(async () => root.render(<Probe />));
    await flush();
    expect(api.calls).toBe(1);
    // The local edit: the server has not applied it yet, and a request now would answer under the old settings.
    const cm = useBrowserStore.getState().activeColormap;
    api.answer = states({ r1: '1', r2: '0' });   // what the server still answers before the POST applies
    await act(async () => useBrowserStore.setState({ activeColormap: { ...cm, qualityFilters: cm.qualityFilters.map(f => ({ ...f, enabled: !f.enabled, minValue: 5 })) } } as never));
    await flush();
    const before = api.calls, sig = latest!.signature, src = signature();
    // The settings POST confirms (useQualityFilterSync): the confirmed revision and the refresh generation advance.
    api.answer = states({ r1: '0', r2: '0' });
    await act(async () => {
      useConfirmedQualityFilters.setState(q => ({ key: 'edited', revision: q.revision + 1 }));
      useBrowserStore.setState(s => ({ refreshGeneration: (s as any).refreshGeneration + 1 }) as never);
    });
    await flush();
    expect(api.calls).toBe(before + 1);
    expect(latest!.groups.map(g => g.id)).toEqual(['sel:0|dsA']);
    expect(latest!.signature).not.toBe(sig);
    expect(signature()).not.toBe(src);
    // Legacy read settings confirmed by the server: asked again too.
    const n = api.calls;
    await act(async () => useConfirmedReadSettings.setState(r => ({ legacy: '[true,100]', revision: r.revision + 1 })));
    await flush();
    expect(api.calls).toBe(n + 1);
  });

  it('Hide read leaves the hidden read out of the groups, as the measures and Python do (audit 63 C-15)', async () => {
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
    await act(async () => root.render(<Probe />));
    await flush();
    expect(latest!.groups.map(g => g.id)).toEqual(['sel:1|dsA', 'sel:0|dsA']);
    const sig = latest!.signature;
    // r1 is the only carrier: hidden, the carriers' group goes (no new states request: the same states, filtered).
    await act(async () => useReadActionsStore.setState({ excludedReadIds: { p1: new Set(['r1']) } } as never));
    await flush();
    expect(latest!.groups.map(g => g.id)).toEqual(['sel:0|dsA']);
    expect(Object.keys(latest!.assignments['sel:dsA'] ?? {})).toEqual(['r2']);
    expect(latest!.signature).not.toBe(sig);
    await act(async () => useReadActionsStore.setState({ excludedReadIds: {} } as never));
    await flush();
    expect(latest!.groups.map(g => g.id)).toEqual(['sel:1|dsA', 'sel:0|dsA']);
  });

  it('a read hidden in another panel of the dataset forms no group either (Hide read in any panel, as Python)', async () => {
    useReadActionsStore.setState({ excludedReadIds: {} } as never);
    useBrowserStore.setState({ datasets: [{ id: 'dsA' }], panels: [{ id: 'pa', contentType: 'dataset', datasetId: 'dsA', stateKey: 'p1' },
      { id: 'pb', contentType: 'dataset', datasetId: 'dsA', stateKey: 'p2' }] } as never);
    await act(async () => root.render(<Probe />));   // the card targets p1 only
    await flush();
    expect(latest!.groups.map(g => g.id)).toEqual(['sel:1|dsA', 'sel:0|dsA']);
    await act(async () => useReadActionsStore.setState({ excludedReadIds: { p2: new Set(['r1']) } } as never));
    await flush();
    expect(latest!.groups.map(g => g.id)).toEqual(['sel:0|dsA']);
  });

  it('the notebook reads the same inputs back: the class selection\'s parameters and the states request\'s read settings', () => {
    useBrowserStore.setState({ minFootprints: -1, classSelectParams: { ...(useBrowserStore.getState() as any).classSelectParams, maxK: 4, notCovered: 'exclude' } } as never);
    const snap = selectionSnapshot(useBrowserStore.getState()) as { params: unknown; states_query: Record<string, string> };
    expect(snap.params).toEqual({ max_k: 4, not_covered: 'exclude' });
    expect(snap.states_query.hide_uncalled).toBe('false');
    // Max gap always, its default too (merge audit 63 Codex r1 #12): the notebook's policy never fills it.
    expect(snap.states_query.max_terminal_gap).toBe('500');
    useBrowserStore.setState({ terminalGapThreshold: 200 } as never);
    expect((selectionSnapshot(useBrowserStore.getState()) as { states_query: Record<string, string> }).states_query.max_terminal_gap).toBe('200');
    useBrowserStore.setState({ hideTerminalGaps: false } as never);
    expect((selectionSnapshot(useBrowserStore.getState()) as { states_query: Record<string, string> }).states_query.max_terminal_gap).toBe('0');
    useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 500 } as never);
  });
});
