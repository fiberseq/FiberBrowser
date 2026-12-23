import { registerLegacyHubProvider } from './legacyRuns';
/**
 * The feature hub (native/feature_hub/DESIGN.md): the singleton analysis panel docked beside the reads, its session
 * state, the core browser providers, and the kinds of hub types. Registered through the same extension points a
 * plugin pack uses; called once from features/register.ts.
 */
import { lazy } from 'react';
import { registerAnalysisPanel } from '../../plugins/registry';
import { registerHubState } from './hubState';
import { registerCoreHubProviders } from './providers';
import { FeatureHubIcon } from './icon';
import { installHubOutlines } from './hubOutlines';
import { installHubSelectionMirror } from './hubSelectionStore';
import { registerClassSelectState } from '../classSelect/state';
import { registerCoreHubTabs } from './coreTabs';
import { registerCompareHubTabs } from './compareTabs';
import { registerFindHubTabs } from './findTabs';
import { hubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';

const Panel = lazy(() => import('./FeatureHubPanel').then(m => ({ default: m.FeatureHubPanel })));
let done = false;

export function registerFeatureHub(): void {
  if (done) return;
  done = true;
  registerHubState();
  registerClassSelectState();
  registerCoreHubProviders();
  registerLegacyHubProvider();
  // The hub's view of the one selection (selectedFeatures), kept in featureHub.selected (HUB_32 P2).
  installHubSelectionMirror();
  installHubOutlines();
  // The hub's tabs (tabRegistry.ts): All feature sets, Combinations, Associate, Overlay (lazy bodies).
  registerCoreHubTabs();
  // Compare › Differential and Quantify (HUB_32 P5), shown with the hub workspace flag on.
  registerCompareHubTabs();
  registerAnalysisPanel({
    contentType: 'feature-hub', label: 'Feature hub', shortLabel: 'Hub', headerColor: '#4f46e5', component: Panel,
    icon: FeatureHubIcon, group: 'find', stripOrder: 1, singleton: true, minUsableWidth: 320,
    // The 3.2 docked hub (flag on) scrolls inside itself, so a hosted Find tab can fill it (Nucleosomes); off, the
    // 3.1.1 panel scrolls in its host as before.
    get bodyLayout() { return hubWorkspaceEnabled() ? 'fill' as const : 'scroll' as const; },
    description: 'Every feature set (scans, footprint classes, NFRs, SVs, peaks, Differences) in one list, with a column per dataset; use hits as anchors, cluster regions or a filter.',
    sessionKeys: ['featureHub'], apiEndpoints: ['/api/scan/*', '/api/features/states'],
  });
  // Find tabs (3.2): Footprint classes and Nucleosomes here; NFR families from the lab pack (lab/nfr/register.tsx).
  registerFindHubTabs();
}
