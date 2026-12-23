/**
 * Audit 63 State rules runs in a mounted tab: a notebook's set_state_rules(rules, run=True) runs the new rules (not the
 * previous render's), and both requests of a run carry one explicit read-filter snapshot, defaults included, so a
 * filter changed while /input runs never reaches /label.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

const calls: Array<{ path: string; query: string; rules: unknown }> = [];
let releaseInput: () => void = () => {};
const releases: Array<() => void> = [];
vi.mock('./api', () => ({
  fetchStateInput: vi.fn(async (scope: { rules: unknown; anchors: unknown[] }, _s: unknown, query: string) => {
    calls.push({ path: 'input', query, rules: scope.rules });
    await new Promise<void>(r => { releaseInput = r; releases.push(r); });
    return { chrom: 'c', start: 0, end: 5000, reads: [], anchors: scope.anchors, datasets: ['d'], truncated: {}, precomputed: {} };
  }),
  labelStates: vi.fn(async (scope: { rules: unknown }, _s: unknown, query: string) => {
    calls.push({ path: 'label', query, rules: scope.rules });
    return { table: [], tsv: '', mode: 'rules', precomputed: {}, datasets: ['d'], layers: {}, truncated: {} };
  }),
  loadRuleFile: vi.fn(), saveRuleFile: vi.fn(), anchorsFromFile: vi.fn(), clearStateLayers: vi.fn(),
}));

import { useBrowserStore } from '../../stores/browserStore';
import { StateRulesTab } from './StateRulesTab';
import { DEFAULT_CONFIG } from './config';
import { registerStateRules } from './register';
import { applyParitySettings } from '../../hooks/jupyterParityBridge';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { explicitReadFilterQuery } from '../../utils/signalFilters';

const flush = async () => { await act(async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); }); };

describe('audit 63: a State rules run in a mounted tab', () => {
  it('runs the rules a notebook just set, with one explicit read-filter snapshot for both requests', async () => {
    registerStateRules();
    setHubWorkspaceEnabled(true, false);
    act(() => {
      useBrowserStore.setState({ chrom: 'c', start: 0, end: 5000, minFootprints: 5,
        datasets: [{ id: 'd', name: 'd' }] as never, genes: [{ id: 'g', name: 'G', chrom: 'c', start: 900, end: 3000, strand: '+' }] as never });
      useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG, anchorMode: 'genes', kinds: ['tss'],
        rules: { name: 'Old', states: [{ id: 'old' }] } as never });
    });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    calls.length = 0;
    act(() => applyParitySettings({ state_rules: { rules: { name: 'New', states: [{ id: 'fresh' }] }, run: 'py-r1' } } as never));
    await flush();
    expect(calls).toHaveLength(1);
    expect(((calls[0].rules as { states: Array<{ id: string }> }).states).map(s => s.id)).toEqual(['fresh']);
    // Defaults are explicit: a later toolbar change can't be added to the second request.
    const q = new URLSearchParams(calls[0].query.slice(1));
    expect(q.get('min_footprints')).toBe('5');
    expect(q.get('hide_uncalled')).toBe('true');
    expect(q.get('spanning')).toBe('false');
    expect(q.get('max_terminal_gap')).toBe('500');      // Max gap at its default is explicit too (merge audit 63)
    act(() => useBrowserStore.getState().setMinFootprints(20));
    act(() => useBrowserStore.setState({ terminalGapThreshold: 200 } as never));
    await act(async () => { releaseInput(); });
    await flush();
    expect(calls.map(c => c.path)).toEqual(['input', 'label']);
    expect(calls[1].query).toBe(calls[0].query);
    expect(explicitReadFilterQuery()).not.toBe(calls[0].query);
    act(() => root.unmount());
    host.remove();
  });

  it('an older run answering late never writes over the newer run (audit 63 o1)', async () => {
    registerStateRules();
    setHubWorkspaceEnabled(true, false);
    act(() => {
      useBrowserStore.setState({ chrom: 'c', start: 0, end: 5000, minFootprints: 5,
        datasets: [{ id: 'd', name: 'd' }] as never, genes: [{ id: 'g', name: 'G', chrom: 'c', start: 900, end: 3000, strand: '+' }] as never });
      useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG, anchorMode: 'genes', kinds: ['tss'] });
    });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    calls.length = 0;
    releases.length = 0;
    act(() => applyParitySettings({ state_rules: { rules: { name: 'A', states: [{ id: 'first' }] }, run: 'py-a' } } as never));
    await flush();
    act(() => applyParitySettings({ state_rules: { rules: { name: 'B', states: [{ id: 'second' }] }, run: 'py-b' } } as never));
    await flush();
    expect(releases).toHaveLength(2);
    expect(useBrowserStore.getState().stateRules.replacedRequests).toEqual(['py-a']);   // the notebook reads it back
    await act(async () => { releases[1](); });          // the newer run finishes first
    await flush();
    const after = useBrowserStore.getState().stateRules;
    expect(after.lastRun?.rules.states.map(x => x.id)).toEqual(['second']);
    expect(after.runRequest).toMatchObject({ id: 'py-b', status: 'done' });
    await act(async () => { releases[0](); });          // the older one answers late
    await flush();
    const late = useBrowserStore.getState().stateRules;
    expect(late.lastRun?.rules.states.map(x => x.id)).toEqual(['second']);
    expect(late.runRequest).toMatchObject({ id: 'py-b', status: 'done' });
    expect(calls.filter(c => c.path === 'label')).toHaveLength(1);
    act(() => root.unmount());
    host.remove();
  });

  it('a run left running across an unmount never overwrites a request queued meanwhile (audit 63 e1)', async () => {
    registerStateRules();
    setHubWorkspaceEnabled(true, false);
    act(() => {
      useBrowserStore.setState({ chrom: 'c', start: 0, end: 5000, minFootprints: 5,
        datasets: [{ id: 'd', name: 'd' }] as never, genes: [{ id: 'g', name: 'G', chrom: 'c', start: 900, end: 3000, strand: '+' }] as never });
      useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG, anchorMode: 'genes', kinds: ['tss'] });
    });
    const host = document.createElement('div');
    document.body.appendChild(host);
    let root = createRoot(host);
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    calls.length = 0;
    releases.length = 0;
    act(() => applyParitySettings({ state_rules: { rules: { name: 'A', states: [{ id: 'first' }] }, run: 'py-u1' } } as never));
    await flush();
    expect(releases).toHaveLength(1);
    act(() => root.unmount());                        // the tab goes away with run A in flight
    act(() => applyParitySettings({ state_rules: { rules: { name: 'B', states: [{ id: 'second' }] }, run: 'py-u2' } } as never));
    await flush();
    const before = useBrowserStore.getState().stateRules.lastRun?.at;
    await act(async () => { releases[0](); });       // A answers while no tab is mounted
    await flush();
    const st = useBrowserStore.getState().stateRules;
    expect(st.runRequest).toMatchObject({ id: 'py-u2', status: 'pending' });
    expect(st.lastRun?.at).toBe(before);
    expect(calls.filter(c => c.path === 'label')).toHaveLength(0);
    root = createRoot(host);
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    await flush();
    await act(async () => { releases[releases.length - 1](); });
    await flush();
    expect(useBrowserStore.getState().stateRules.runRequest).toMatchObject({ id: 'py-u2', status: 'done' });
    act(() => root.unmount());
    host.remove();
  });

  it('new settings without a run drop a request still waiting to run (audit 63 e2)', async () => {
    registerStateRules();
    setHubWorkspaceEnabled(true, false);
    // No tab mounted: the request waits.
    act(() => applyParitySettings({ state_rules: { rules: { name: 'A', states: [{ id: 'first' }] }, run: 'py-w1' } } as never));
    act(() => applyParitySettings({ state_rules: { rules: { name: 'B', states: [{ id: 'second' }] } } } as never));
    const st = useBrowserStore.getState().stateRules;
    expect(st.runRequest).toMatchObject({ id: 'py-w1', status: 'error' });
    expect(st.replacedRequests).toContain('py-w1');
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    calls.length = 0;
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    await flush();
    expect(calls).toHaveLength(0);                     // nothing runs B under A's request
    act(() => root.unmount());
    host.remove();
  });

  it('new settings drop an anonymous run=True still waiting too (audit 63 e3)', async () => {
    registerStateRules();
    setHubWorkspaceEnabled(true, false);
    act(() => applyParitySettings({ state_rules: { rules: { name: 'A', states: [{ id: 'first' }] }, run: true } } as never));
    act(() => applyParitySettings({ state_rules: { rules: { name: 'B', states: [{ id: 'second' }] } } } as never));
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    calls.length = 0;
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    await flush();
    expect(calls).toHaveLength(0);
    act(() => root.unmount());
    host.remove();
  });
});
