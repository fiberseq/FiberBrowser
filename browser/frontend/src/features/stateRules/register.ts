/**
 * Find › State rules (HUB_32 P5b): the store extension, the hub provider of state feature sets and the hub tab
 * (section 'find', order 40, after Footprints 10, NFRs 20 and Nucleosomes 30). The tab has no 3.1.1 form (`classic`),
 * so it shows only with the hub workspace on (the 3.2 default). Called once from features/register.ts.
 *
 * It replaces the Transcription panel (removed in 3.2 P8): `transcription-state` is a retired panel type. Its rail
 * tile and ⌘K item are gone, and every opener (links, copilot, Jupyter open_panel, the Export data and rule menus)
 * opens this tab. A session with the panel open lands here through the hub's session migration
 * (hub/hubMigration.ts, stateRules/migration.ts). The plugin stays registered for sessions and the shared
 * gene/filter state. With the 3.2.x escape hatch (?hub_workspace=0) the Transcription panel works as in 3.1.
 */
import { createElement, lazy } from 'react';
import { registerRetiredPanel } from '../../plugins/registry';
import { useBrowserStore } from '../../stores/browserStore';
import { hubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { useWorkspaceStore } from '../plots/workspace';
import { registerHubTab } from '../hub/tabRegistry';
import { registerStateRulesState } from './state';
import { registerStateRuleProvider } from './provider';
import { STATE_RULES_COLOUR, StateRulesIcon } from './icon';

const Body = lazy(() => import('./StateRulesTab').then(m => ({ default: m.StateRulesTab })));

export const STATE_RULES_META_REFUSAL = 'Not on a meta-locus: state rules read each anchor\'s own genome coordinates. Go back to the real locus and use the sites\' BED file as anchors (BED sites).';

/** Open Find › State rules: in the full-window hub if that is open, else the docked hub (never the full window). */
export function openStateRulesTab(): void {
  const st = useBrowserStore.getState();
  st.setFeatureHub?.(h => ({ ui: { ...h.ui, offset: 0, tab: 'state-rules' } }));
  if (useWorkspaceStore.getState().view === 'hub') return;
  st.openAnalysisPanel('feature-hub' as never);
}

let done = false;
export function registerStateRules(): void {
  if (done) return;
  done = true;
  registerStateRulesState();
  registerStateRuleProvider();
  registerHubTab({
    id: 'state-rules', section: 'find', label: 'State rules', colour: STATE_RULES_COLOUR, icon: createElement(StateRulesIcon, { size: 14 }),
    order: 40, component: Body, metaLocus: { refuse: STATE_RULES_META_REFUSAL },
    description: 'Per-read states at TSSs, TESs or sites from your rule set: shares per dataset, joint states, state layers on the reads.',
  });
  registerRetiredPanel('transcription-state', openStateRulesTab, { when: () => hubWorkspaceEnabled(), dropPaletteItem: true });
}
