/**
 * Audit 63 e4, State rules runs and notebook requests: a run that failed and then lost the slot reads back as failed;
 * a restored or imported session makes a run in flight stale (it never publishes into the restored session); an
 * anonymous run=True replaces a named request still waiting; duplicate anchor ids are one anchor in the run.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

const calls: Array<{ path: string; anchors: Array<{ id: string }> }> = [];
const releases: Array<() => void> = [];
const labelAnswers: Array<() => Promise<unknown>> = [];
vi.mock('./api', () => ({
  fetchStateInput: vi.fn(async (scope: { anchors: Array<{ id: string }> }) => {
    calls.push({ path: 'input', anchors: scope.anchors });
    await new Promise<void>(r => { releases.push(r); });
    return { chrom: 'c', start: 0, end: 5000, reads: [], anchors: scope.anchors, datasets: ['d'], truncated: {}, precomputed: {} };
  }),
  labelStates: vi.fn(async () => {
    calls.push({ path: 'label', anchors: [] });
    const next = labelAnswers.shift();
    if (next) return next();
    return { table: [], tsv: '', mode: 'rules', precomputed: {}, datasets: ['d'], layers: {}, truncated: {} };
  }),
  loadRuleFile: vi.fn(), saveRuleFile: vi.fn(), clearStateLayers: vi.fn(),
  anchorsFromFile: vi.fn(async () => ({ anchors: [
    { id: 'tss1', kind: 'site', chrom: 'c', pos: 1000, strand: '+', label: 'G1' },
    { id: 'tss1', kind: 'site', chrom: 'c', pos: 1000, strand: '+', label: 'G2' },   // a second gene, the same TSS
    { id: 'tss2', kind: 'site', chrom: 'c', pos: 3000, strand: '+', label: 'G3' },
  ] })),
}));

import { useBrowserStore } from '../../stores/browserStore';
import { storeExtensions } from '../../stores/storeExtensions';
import { StateRulesTab } from './StateRulesTab';
import { configSnapshot, DEFAULT_CONFIG, takeStateRulesRunRequest } from './config';
import { registerStateRules } from './register';
import { applyParitySettings } from '../../hooks/jupyterParityBridge';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';

const flush = async () => { await act(async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); }); };

function setup(patch: Record<string, unknown> = {}) {
  registerStateRules();
  setHubWorkspaceEnabled(true, false);
  takeStateRulesRunRequest();     // nothing queued by an earlier test
  act(() => {
    useBrowserStore.setState({ chrom: 'c', start: 0, end: 5000, minFootprints: 5,
      datasets: [{ id: 'd', name: 'd' }] as never, genes: [{ id: 'g', name: 'G', chrom: 'c', start: 900, end: 3000, strand: '+' }] as never });
    useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG, anchorMode: 'genes', kinds: ['tss'], runRequest: null,
      replacedRequests: undefined, requestOutcomes: undefined, ...patch } as never);
  });
  calls.length = 0;
  releases.length = 0;
  labelAnswers.length = 0;
}
let lastHost: HTMLElement | null = null;
function mount() {
  const host = document.createElement('div');
  document.body.appendChild(host);
  lastHost = host;
  const root = createRoot(host);
  act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
  return () => { act(() => root.unmount()); host.remove(); };
}
const outcome = (id: string) => (configSnapshot(useBrowserStore.getState().stateRules).request_outcomes as Array<{ id: string; status: string; message: string | null }>)
  .find(o => o.id === id);

describe('audit 63 e4: State rules run outcomes', () => {
  it('a run whose server check failed reads back as failed after a newer request took the slot', async () => {
    setup();
    const unmount = mount();
    let failLabel: (e: Error) => void = () => {};
    labelAnswers.push(() => new Promise((_, reject) => { failLabel = reject; }));
    act(() => applyParitySettings({ state_rules: { run: 'py-a' } } as never));
    await flush();
    await act(async () => { releases[0](); });          // A publishes its table, then waits for /label
    await flush();
    expect(useBrowserStore.getState().stateRules.lastRun?.request).toBe('py-a');
    await act(async () => { failLabel(new Error('label failed')); });
    await flush();
    unmount();                                          // B arrives with no tab: it takes the slot and waits
    act(() => applyParitySettings({ state_rules: { run: 'py-b' } } as never));
    const st = useBrowserStore.getState().stateRules;
    expect(st.runRequest).toMatchObject({ id: 'py-b', status: 'pending' });
    expect(st.lastRun?.request).toBe('py-a');
    expect(outcome('py-a')).toMatchObject({ status: 'error', message: 'label failed' });
  });

  it('a done run keeps its done outcome whoever owns the slot later', async () => {
    setup();
    const unmount = mount();
    act(() => applyParitySettings({ state_rules: { run: 'py-ok' } } as never));
    await flush();
    await act(async () => { releases[0](); });
    await flush();
    await flush();
    expect(useBrowserStore.getState().stateRules.runRequest).toMatchObject({ id: 'py-ok', status: 'done' });
    expect(outcome('py-ok')).toMatchObject({ status: 'done' });
    unmount();
  });

  it('importing a session while a run awaits /input makes that run stale: it never publishes into the session', async () => {
    setup();
    const unmount = mount();
    act(() => applyParitySettings({ state_rules: { rules: { name: 'A', states: [{ id: 'a' }] }, run: 'py-s1' } } as never));
    await flush();
    expect(releases).toHaveLength(1);
    const ext = storeExtensions().find(e => e.id === 'stateRules')!;
    act(() => useBrowserStore.setState(ext.importSession!({ stateRules: { ...DEFAULT_CONFIG, rules: { name: 'B', states: [{ id: 'b' }] } } },
      useBrowserStore.getState()) as never));
    await act(async () => { releases[0](); });
    await flush();
    const st = useBrowserStore.getState().stateRules;
    expect(st.lastRun).toBeNull();                       // A's old table is not in B
    expect(st.rules.name).toBe('B');
    expect(calls.filter(c => c.path === 'label')).toHaveLength(0);
    expect(st.replacedRequests).toContain('py-s1');
    expect(outcome('py-s1')).toMatchObject({ status: 'replaced' });
    unmount();
  });

  it('an undo snapshot with the same State rules settings leaves a run in flight alone', async () => {
    setup();
    const unmount = mount();
    act(() => applyParitySettings({ state_rules: { run: 'py-u' } } as never));
    await flush();
    const ext = storeExtensions().find(e => e.id === 'stateRules')!;
    const saved = ext.serialize(useBrowserStore.getState());
    act(() => useBrowserStore.setState(ext.restoreSnapshot!(saved) as never));
    await act(async () => { releases[0](); });
    await flush();
    expect(useBrowserStore.getState().stateRules.runRequest).toMatchObject({ id: 'py-u', status: 'done' });
    unmount();
  });

  it('a restored snapshot with other settings drops a queued request and records it replaced', () => {
    setup();
    act(() => applyParitySettings({ state_rules: { run: 'py-q' } } as never));     // no tab: it waits
    const ext = storeExtensions().find(e => e.id === 'stateRules')!;
    act(() => useBrowserStore.setState(ext.restoreSnapshot!({ stateRules: { ...DEFAULT_CONFIG, path: 'other.json' } }) as never));
    const st = useBrowserStore.getState().stateRules;
    expect(st.path).toBe('other.json');
    expect(st.runRequest).toMatchObject({ id: 'py-q', status: 'error' });
    expect(outcome('py-q')).toMatchObject({ status: 'replaced' });
  });

  it('an anonymous run=True replaces a named request still waiting (no tab mounted)', () => {
    setup();
    act(() => applyParitySettings({ state_rules: { run: 'py-named' } } as never));
    act(() => applyParitySettings({ state_rules: { run: true } } as never));
    const st = useBrowserStore.getState().stateRules;
    expect(st.replacedRequests).toContain('py-named');
    expect(st.runRequest).toMatchObject({ id: 'py-named', status: 'error' });
    expect(outcome('py-named')).toMatchObject({ status: 'replaced' });
  });

  it('two anchors with one id (two genes sharing a TSS) are one anchor in the run', async () => {
    setup({ anchorMode: 'bed', bedPath: '/x.bed' });
    const unmount = mount();
    act(() => applyParitySettings({ state_rules: { run: 'py-dup' } } as never));
    await flush();
    expect(calls[0].anchors.map(a => a.id)).toEqual(['tss1', 'tss2']);
    await act(async () => { releases[0](); });
    await flush();
    const run = useBrowserStore.getState().stateRules.lastRun!;
    expect(run.anchors.map(a => a.id)).toEqual(['tss1', 'tss2']);
    expect(run.joint).toMatchObject({ a: 'tss1', b: 'tss2' });   // never the anchor against itself
    unmount();
  });

  it('an imported session with the same rules still drops a queued request (another session: audit 63 e5)', async () => {
    setup();
    act(() => applyParitySettings({ state_rules: { run: 'py-same' } } as never));        // queued, no tab
    const ext = storeExtensions().find(e => e.id === 'stateRules')!;
    const same = ext.serialize(useBrowserStore.getState()).stateRules;
    act(() => useBrowserStore.setState(ext.importSession!({ stateRules: same }, useBrowserStore.getState()) as never));
    expect(outcome('py-same')).toMatchObject({ status: 'replaced' });
    const unmount = mount();
    await flush();
    expect(calls).toHaveLength(0);                       // nothing runs in the imported session under py-same
    unmount();
  });

  it('a run a restore made stale, with no newer run, leaves the Run button usable (audit 63 e5)', async () => {
    setup();
    const unmount = mount();
    const button = () => lastHost!.querySelector('[data-testid="sr-run"]') as HTMLButtonElement;
    act(() => { button().click(); });
    await flush();
    expect(button().textContent).toBe('Labelling…');
    const ext = storeExtensions().find(e => e.id === 'stateRules')!;
    act(() => useBrowserStore.setState(ext.restoreSnapshot!({ stateRules: { ...DEFAULT_CONFIG, path: 'restored.json' } }) as never));
    await act(async () => { releases[0](); });
    await flush();
    expect(useBrowserStore.getState().stateRules.lastRun).toBeNull();
    expect(button().textContent).not.toBe('Labelling…');
    expect(button().disabled).toBe(false);
    unmount();
  });

  it('a refused request (classic hub) replaces a queued one: it never runs the new settings later (audit 63 e5)', async () => {
    setup();
    act(() => applyParitySettings({ state_rules: { rules: { name: 'A', states: [{ id: 'a' }] }, run: 'py-qa' } } as never));
    setHubWorkspaceEnabled(false, false);
    act(() => applyParitySettings({ state_rules: { rules: { name: 'B', states: [{ id: 'b' }] }, run: 'py-qb' } } as never));
    setHubWorkspaceEnabled(true, false);
    expect(outcome('py-qa')).toMatchObject({ status: 'replaced' });
    expect(useBrowserStore.getState().stateRules.runRequest).toMatchObject({ id: 'py-qb', status: 'refused' });
    const unmount = mount();
    await flush();
    expect(calls).toHaveLength(0);
    unmount();
  });

  it('two refusals in one batch: each request reads back its own refusal (audit 63 e6)', () => {
    setup();
    setHubWorkspaceEnabled(false, false);
    act(() => applyParitySettings({ state_rules: { run: 'py-r1' } } as never));
    act(() => applyParitySettings({ state_rules: { run: 'py-r2' } } as never));
    setHubWorkspaceEnabled(true, false);
    expect(outcome('py-r1')).toMatchObject({ status: 'refused' });
    expect(outcome('py-r2')).toMatchObject({ status: 'refused' });
  });
});
