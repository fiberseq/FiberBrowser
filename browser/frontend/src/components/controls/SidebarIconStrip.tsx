import { useBrowserStore } from '../../stores/browserStore';
import { useShallow } from 'zustand/react/shallow';
import { Settings, Sparkles, Sun, Moon } from '../ui/Icons';
import { setSettingsSearchQuery, useSettingsSearchStore } from '../../utils/settingsSearchStore';
import { usePanelLauncherStore } from '../../stores/panelLauncherStore';
import { findOpenAnalysisPanel } from '../../plugins/registry';
import { showDrawerPanel } from '../../stores/drawerTabsStore';
import { isPublicServerPage } from '../../utils/publicServerFlag';
import { isCopilotIncluded } from '../../utils/copilotIncluded';
import { requestOpenCopilotTab } from '../../utils/copilotBubbleStore';
import { PanelRail } from './PanelRail';

const ICON_STRIP_WIDTH = 40;

export function SidebarIconStrip() {
  const {
    sidebarOpen, setSidebarOpen, darkMode, toggleDarkMode, panels,
    openAnalysisPanel, closeAnalysisPanel, publicMode,
  } = useBrowserStore(useShallow(s => ({
    sidebarOpen: s.sidebarOpen,
    setSidebarOpen: s.setSidebarOpen,
    darkMode: s.darkMode,
    toggleDarkMode: s.toggleDarkMode,
    panels: s.panels,
    openAnalysisPanel: s.openAnalysisPanel,
    closeAnalysisPanel: s.closeAnalysisPanel,
    publicMode: s.publicMode,
  })));
  // Rail mode (Settings › Reads & Display › Analysis panels): the panel launchers sit
  // under the settings gear & AI button.
  const railMode = usePanelLauncherStore(s => s.mode) === 'rail';
  const showAiButton = !publicMode && !isPublicServerPage() && isCopilotIncluded();
  const copilotPanel = findOpenAnalysisPanel(panels, 'history');
  const copilotOpen = Boolean(copilotPanel);

  const handleToggleSettings = () => {
    if (sidebarOpen) {
      setSidebarOpen(false);
      return;
    }
    if (useSettingsSearchStore.getState().query) setSettingsSearchQuery('');
    setSidebarOpen(true);
  };

  const handleToggleCopilot = () => {
    if (copilotPanel) {
      if (showDrawerPanel(copilotPanel.id)) return;
      closeAnalysisPanel(copilotPanel.id);
      return;
    }
    requestOpenCopilotTab();
    openAnalysisPanel('history');
  };

  return (
    <div
      className="flex min-h-0 shrink-0 flex-col items-center gap-0.5 py-1.5 border-l border-line/70 bg-surface-sunken/90 dark:border-white/10 dark:bg-dark-bg/90"
      style={{ width: ICON_STRIP_WIDTH }}
      data-testid="sidebar-rail"
      data-panel-launcher-mode={railMode ? 'rail' : 'strip'}
    >
      {/* Top rail actions: Settings gear + AI / Copilot (MCP & local) */}
      <div className="flex shrink-0 flex-col items-center gap-0.5" role="group" aria-label="Settings" data-testid="settings-rail-sections">
        <button
          type="button"
          onClick={handleToggleSettings}
          className={`relative fb-rail-btn h-8 w-8 shrink-0 ${sidebarOpen ? 'fb-icon-btn-active' : ''}`}
          title={sidebarOpen ? 'Settings (click to close, Cmd/Ctrl+B)' : 'Settings (Cmd/Ctrl+B)'}
          aria-label="Settings"
          aria-pressed={sidebarOpen}
          data-testid="settings-rail-toggle"
        >
          {sidebarOpen && <span className="absolute -left-1 top-1.5 bottom-1.5 w-[3px] rounded-full bg-brand-600 dark:bg-brand-400" aria-hidden="true" />}
          <Settings size={16} />
        </button>
        {showAiButton && (
          <button
            type="button"
            onClick={handleToggleCopilot}
            className={`relative fb-rail-btn h-8 w-8 shrink-0 ${
              copilotOpen
                ? 'fb-icon-btn-active'
                : 'text-brand-600 hover:text-brand-700 dark:text-brand-400 dark:hover:text-brand-300'
            }`}
            title={copilotOpen ? 'AI & Copilot (click to close)' : 'AI & Copilot — Connect Antigravity / Codex (MCP) or local Copilot (⌘J)'}
            aria-label="AI and Copilot"
            aria-pressed={copilotOpen}
            data-testid="ai-rail-toggle"
          >
            {copilotOpen && <span className="absolute -left-1 top-1.5 bottom-1.5 w-[3px] rounded-full bg-brand-600 dark:bg-brand-400" aria-hidden="true" />}
            <Sparkles size={16} />
          </button>
        )}
      </div>

      {/* The analysis panel launchers (rail mode), else a spacer. */}
      {railMode ? <PanelRail /> : <div className="flex-1" />}

      {/* Dark mode toggle */}
      <button
        onClick={toggleDarkMode}
        className="fb-rail-btn mt-0.5 mb-1 shrink-0"
        title={darkMode ? 'Switch to light mode' : 'Switch to dark mode'}
        aria-label={darkMode ? 'Light mode' : 'Dark mode'}
      >
        {darkMode ? <Sun size={15} /> : <Moon size={15} />}
      </button>
    </div>
  );
}

export { ICON_STRIP_WIDTH };
