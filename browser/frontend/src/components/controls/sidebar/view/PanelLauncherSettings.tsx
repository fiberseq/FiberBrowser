import { usePanelLauncherStore, type PanelLauncherMode } from '../../../../stores/panelLauncherStore';
import { defineSettings, inSidebar } from '../../../../utils/settingsCatalog';
import { SidebarSettingRow, SidebarSettingToggle } from '../shared/SidebarSetting';
import { useRailFoldStore } from '../../../../stores/railFoldStore';
import { useMinimizedBarStore, type MinimizedBarPosition } from '../../../../stores/minimizedBarStore';

export const PANEL_LAUNCHER_SETTINGS = defineSettings({
  mode: {
    id: 'view.panel-launcher',
    label: 'Analysis panels in the sidebar rail',
    keywords: [
      'analysis strip', 'panel strip', 'panel buttons', 'chips', 'side rail', 'sidebar rail', 'launcher',
      'panels on the side', 'move panels', 'tray', 'more room for reads', 'layout', 'classic', 'old layout',
    ],
    location: inSidebar('view.display'),
    toggle: {
      get: () => usePanelLauncherStore.getState().mode === 'rail',
      set: on => usePanelLauncherStore.getState().setMode(on ? 'rail' : 'strip'),
    },
  },
  minimizedBar: {
    id: 'view.minimized-bar',
    label: 'Minimized panels bar above the datasets',
    keywords: [
      'minimized panels', 'minimised', 'minimize', 'restore panel', 'minimized bar', 'hidden panels', 'lost panels',
      'tray', 'bar position', 'below the datasets', 'above the datasets',
    ],
    location: inSidebar('view.display'),
    toggle: {
      get: () => useMinimizedBarStore.getState().position === 'above-datasets',
      set: on => useMinimizedBarStore.getState().setPosition(on ? 'above-datasets' : 'below-datasets'),
    },
  },
  autoFold: {
    id: 'view.rail-auto-fold',
    label: 'Keep the open panel\'s rail group unfolded',
    keywords: ['rail groups', 'fold', 'folded', 'unfold', 'collapse groups', 'colour strip', 'railAutoFold', 'auto fold'],
    location: inSidebar('view.display'),
    toggle: {
      get: () => useRailFoldStore.getState().autoFold,
      set: on => useRailFoldStore.getState().setAutoFold(on),
    },
  },
});

const OPTIONS: Array<{ value: PanelLauncherMode; label: string; title: string }> = [
  { value: 'rail', label: 'Sidebar rail', title: 'Panel tiles in the rail at the right edge, under the settings icons (the default); the reads get the full height' },
  { value: 'strip', label: 'Strip (classic)', title: 'The classic row of panel buttons above the reads' },
];

const BAR_OPTIONS: Array<{ value: MinimizedBarPosition; label: string; title: string }> = [
  { value: 'below-datasets', label: 'Below the datasets', title: 'Directly below the dataset panels, above the analysis panels (the default)' },
  { value: 'above-datasets', label: 'Above the datasets', title: 'Between the main controls and the dataset panels' },
];

/** Settings › Reads & Display: where the minimized-panels bar sits (per viewer, not saved in sessions). */
function MinimizedBarSetting() {
  const position = useMinimizedBarStore(s => s.position);
  const setPosition = useMinimizedBarStore(s => s.setPosition);
  return (
    <SidebarSettingRow
      setting={PANEL_LAUNCHER_SETTINGS.minimizedBar}
      label="Minimized panels"
      helpText="Where the bar of minimized panels sits (shown only while a panel is minimized): directly below the dataset panels (the default), or between the main controls and the datasets. Click a label to restore its panel, drag it onto the panels to restore it there, right-click for more. Remembered on this computer, not in sessions."
    >
      <div role="radiogroup" aria-label="Minimized panels bar" data-testid="minimized-bar-position-setting"
        onKeyDown={e => {
          if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return;
          e.preventDefault();
          e.stopPropagation();
          const next = BAR_OPTIONS.find(o => o.value !== position)!;
          setPosition(next.value);
          (e.currentTarget.querySelector(`[data-testid="minimized-bar-position-${next.value}"]`) as HTMLElement | null)?.focus();
        }}
        className="flex flex-1 overflow-hidden rounded-md border border-slate-200 dark:border-white/10">
        {BAR_OPTIONS.map(option => (
          <button key={option.value} type="button" role="radio" aria-checked={position === option.value}
            tabIndex={position === option.value ? 0 : -1} title={option.title}
            onClick={() => setPosition(option.value)}
            data-testid={`minimized-bar-position-${option.value}`}
            className={`flex-1 whitespace-nowrap px-2 py-[3px] text-[11px] font-medium transition-colors ${position === option.value
              ? 'bg-brand-600 text-white dark:bg-brand-500'
              : 'text-gray-600 hover:bg-gray-900/[0.05] dark:text-gray-300 dark:hover:bg-white/10'}`}>
            {option.label}
          </button>
        ))}
      </div>
    </SidebarSettingRow>
  );
}

/** Settings › Reads & Display › Read Display: where the analysis panel buttons are, the rail (default) or the classic strip (per viewer, not saved in sessions). */
export function PanelLauncherSettings() {
  const mode = usePanelLauncherStore(s => s.mode);
  const setMode = usePanelLauncherStore(s => s.setMode);
  const autoFold = useRailFoldStore(s => s.autoFold);
  const setAutoFold = useRailFoldStore(s => s.setAutoFold);
  return (
    <>
    <SidebarSettingRow
      setting={PANEL_LAUNCHER_SETTINGS.mode}
      label="Analysis panels"
      helpText="Where the analysis panel buttons are: coloured tiles in the sidebar rail at the right edge (the default), or the classic strip of buttons above the reads. Remembered on this computer, not in sessions."
    >
      <div
        role="radiogroup"
        aria-label="Analysis panels"
        onKeyDown={e => {
          // Radio keys: the arrows choose (and focus) the other option.
          if (!['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) return;
          e.preventDefault();
          e.stopPropagation();
          const at = OPTIONS.findIndex(o => o.value === mode);
          const next = OPTIONS[(at + (e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? OPTIONS.length - 1 : 1)) % OPTIONS.length];
          setMode(next.value);
          (e.currentTarget.querySelector(`[data-testid="panel-launcher-${next.value}"]`) as HTMLElement | null)?.focus();
        }}
        className="flex flex-1 overflow-hidden rounded-md border border-slate-200 dark:border-white/10" data-testid="panel-launcher-setting">
        {OPTIONS.map(option => (
          <button
            key={option.value}
            type="button"
            role="radio"
            aria-checked={mode === option.value}
            tabIndex={mode === option.value ? 0 : -1}
            title={option.title}
            onClick={() => setMode(option.value)}
            data-testid={`panel-launcher-${option.value}`}
            className={`flex-1 whitespace-nowrap px-2 py-[3px] text-[11px] font-medium transition-colors ${mode === option.value
              ? 'bg-brand-600 text-white dark:bg-brand-500'
              : 'text-gray-600 hover:bg-gray-900/[0.05] dark:text-gray-300 dark:hover:bg-white/10'}`}
          >
            {option.label}
          </button>
        ))}
      </div>
    </SidebarSettingRow>
    <SidebarSettingToggle
      setting={PANEL_LAUNCHER_SETTINGS.autoFold}
      checked={autoFold}
      onChange={setAutoFold}
      disabled={mode !== 'rail'}
      className="ml-1 mt-1"
      helpText="The rail's groups fold to colour strips from their headers (Compare, View and Tools start folded; Data too in a window under 960 px tall). On: a group with an open panel stays unfolded, so its tile shows. Remembered on this computer, not in sessions."
    />
    <MinimizedBarSetting />
    </>
  );
}
