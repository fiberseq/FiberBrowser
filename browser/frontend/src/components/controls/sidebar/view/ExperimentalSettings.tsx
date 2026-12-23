import { hubWorkspaceEnabled, setHubWorkspaceEnabled, useHubWorkspaceEnabled } from '../../../../features/plots/hubWorkspaceFlag';
import { setVariantsClassic, useVariantsClassic, variantsClassic } from '../../../../features/variants/variantsClassicFlag';
import { defineSettings, inSidebar } from '../../../../utils/settingsCatalog';
import { hubFindParams, setHubFindParam, useHubFindParams } from '../../../../features/hub/findParams';
import { SidebarSettingToggle } from '../shared/SidebarSetting';

export const EXPERIMENTAL_SETTINGS = defineSettings({
  hubWorkspace: {
    id: 'view.experimental.hub-workspace',
    label: 'Feature hub workspace',
    keywords: ['hub', 'feature hub', 'workspace', 'full window', 'escape hatch', '3.1 layout', 'classic'],
    location: inSidebar('view.display'),
    toggle: { get: () => hubWorkspaceEnabled(), set: on => setHubWorkspaceEnabled(on) },
  },
  variantsClassic: {
    id: 'view.experimental.variants-classic',
    label: 'Classic Variants layout (3.2.0)',
    keywords: ['variants', 'insertion lens', 'lens', 'graph view', 'classic', 'escape hatch', '3.2.0 layout', 'snps', 'combinations', 'svs'],
    location: inSidebar('view.display'),
    toggle: { get: () => variantsClassic(), set: on => setVariantsClassic(on) },
  },
  hubFindShortcuts: {
    id: 'view.experimental.hub-find-shortcuts',
    label: 'Keep Find shortcuts in the side rail',
    keywords: ['hub', 'rail', 'shortcuts', 'footprints', 'nfrs', 'nucleosomes', 'tiles'],
    location: inSidebar('view.display'),
    toggle: { get: () => hubFindParams().hubFindShortcuts, set: on => setHubFindParam('hubFindShortcuts', on) },
  },
  sessionLegacyPanels: {
    id: 'view.experimental.session-legacy-panels',
    label: 'Save sessions that FiberBrowser 3.1 can open',
    keywords: ['session', 'legacy', '3.1', 'compatibility', 'footprints', 'nfrs', 'nucleosomes'],
    location: inSidebar('view.display'),
    toggle: { get: () => hubFindParams().sessionLegacyPanels, set: on => setHubFindParam('sessionLegacyPanels', on) },
  },
});

/**
 * Settings › Reads & Display › Read Display: the Feature hub workspace (on in 3.2) and its parameters. The workspace
 * toggle is only the escape hatch (features/plots/hubWorkspaceFlag), kept for 3.2.x and removed in 3.3; `?hub_workspace=0`
 * in the URL does the same. Remembered in this computer's browser storage, not in sessions.
 */
export function ExperimentalSettings() {
  const hub = useHubWorkspaceEnabled();
  const classicVariants = useVariantsClassic();
  const find = useHubFindParams();
  return (
    <div data-testid="experimental-settings">
      <SidebarSettingToggle
        setting={EXPERIMENTAL_SETTINGS.hubWorkspace}
        checked={hub}
        onChange={on => setHubWorkspaceEnabled(on)}
        helpText="The Feature hub full window beside Browser and Plots (H), with Footprints, NFRs and Nucleosomes as its Find tabs. Turning it off brings back the 3.1 layout (those three as rail panels) until FiberBrowser 3.3; ?hub_workspace=0 in the address does the same."
      />
      <SidebarSettingToggle
        setting={EXPERIMENTAL_SETTINGS.variantsClassic}
        checked={classicVariants}
        onChange={on => setVariantsClassic(on)}
        helpText="The Variants panel as in 3.2.0: SNPs, Combinations and SVs tabs, the Insertion lens as a panel of its own and the Graph view tile. Off (the default): one Variants panel with Find, Inspect, Genotype and Compare. Kept for FiberBrowser 3.2.x; ?variants_classic=1 in the address does the same."
      />
      {hub && <>
        <SidebarSettingToggle
          setting={EXPERIMENTAL_SETTINGS.hubFindShortcuts}
          checked={find.hubFindShortcuts}
          onChange={on => setHubFindParam('hubFindShortcuts', on)}
          helpText="Keep the Footprints, NFRs and Nucleosomes rail tiles: each opens the docked Feature hub at its Find tab. Off: the hub's tab strip and ⌘K open them."
        />
        <SidebarSettingToggle
          setting={EXPERIMENTAL_SETTINGS.sessionLegacyPanels}
          checked={find.sessionLegacyPanels}
          onChange={on => setHubFindParam('sessionLegacyPanels', on)}
          helpText="A saved session also lists the hub's active Find tab as its 3.1 panel, so FiberBrowser 3.1 opens it. Loading it here merges it back into the hub."
        />
      </>}
    </div>
  );
}
