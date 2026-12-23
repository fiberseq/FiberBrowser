/** Audit 63 e8: a read whose source keeps no whole span for a call the region cut is evaluated on the clipped call,
 *  never left out; the run keeps the count (saved, in the tab and in the hub set's provenance). */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it } from 'vitest';
import { normalizeRuleSet } from './schema';
import type { StateAnchor } from './engine';
import { DEFAULT_CONFIG, normalizeConfig, type StateRun } from './config';
import { stateRuleSets } from './provider';
import { useBrowserStore } from '../../stores/browserStore';
import { StateRulesTab } from './StateRulesTab';
import { registerStateRules } from './register';
import { setHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';

const anchor: StateAnchor = { id: 'a', kind: 'tss', chrom: 'c', pos: 1000, strand: '+', label: 'A TSS' };
const run: StateRun = { at: 1, mode: 'rules', chrom: 'c', start: 0, end: 5000, datasets: ['d'], anchors: [anchor],
  rules: normalizeRuleSet({ states: [{ id: 's', window: { from: -20, to: 20 } }] }), readCount: 3, truncated: {},
  table: [{ anchor: 'a', state: 's', dataset: 'd', k: 1, n: 3, share: 1 / 3, lo: 0.1, hi: 0.8 }], clipped: { d: 2 } };

describe('reads evaluated on a clipped call (audit 63 e8)', () => {
  it('a saved run keeps the count', () => {
    expect(normalizeConfig({ ...DEFAULT_CONFIG, lastRun: run }).lastRun?.clipped).toEqual({ d: 2 });
  });

  it("the hub set's provenance names them", () => {
    const s = { ...useBrowserStore.getState(), stateRules: { ...DEFAULT_CONFIG, lastRun: run } };
    const sets = stateRuleSets(s as never, { chrom: 'c', start: 0, end: 5000 });
    expect(sets[0].provenance?.summary).toContain('2 reads evaluated on a clipped call');
  });

  it('the tab shows the count per dataset', () => {
    registerStateRules();
    setHubWorkspaceEnabled(true, false);
    act(() => {
      useBrowserStore.setState({ chrom: 'c', start: 0, end: 5000, datasets: [{ id: 'd', name: 'd' }] as never } as never);
      useBrowserStore.getState().setStateRules({ ...DEFAULT_CONFIG, lastRun: run } as never);
    });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    act(() => root.render(<StateRulesTab host="hub" width={1000} height={800} isFullView />));
    expect(host.querySelector('[data-testid="sr-clipped"]')?.textContent).toContain('2 reads evaluated on a clipped call');
    act(() => root.unmount());
    host.remove();
  });
});
