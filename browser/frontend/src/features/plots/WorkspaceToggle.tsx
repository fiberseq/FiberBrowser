/**
 * The Browser · Hub · Plots workspace switcher, rendered as a compact horizontal
 * segmented pill in the top toolbar (stays visible across Browser, Hub, and Plots).
 * Browser: the reads. Hub: the Feature hub full window (H). Plots: the Plots
 * workspace (P). Esc returns to Browser.
 */
import type { ReactNode } from 'react';
import { BarChart, Reads } from '../../components/ui/Icons';
import { FeatureHubIcon } from '../hub/icon';
import { setWorkspace, toggleFeatureHub, useWorkspaceStore } from './workspace';
import { useHubWorkspaceEnabled } from './hubWorkspaceFlag';

function Item({ on, label, title, testId, compact, onClick, children }: {
  on: boolean; label: string; title: string; testId: string; compact?: boolean; onClick: () => void; children: ReactNode;
}) {
  return (
    <button
      type="button"
      aria-pressed={on}
      aria-label={label}
      title={title}
      data-testid={testId}
      onClick={onClick}
      className={`inline-flex h-[24px] shrink-0 items-center justify-center gap-1 rounded-[5px] px-1.5 text-[11px] font-medium leading-none transition-colors ${
        on
          ? 'bg-white text-brand-700 shadow-sm ring-1 ring-slate-200/80 dark:bg-white/[0.14] dark:text-brand-200 dark:ring-white/15'
          : 'text-slate-600 hover:text-slate-900 dark:text-slate-400 dark:hover:text-slate-100'
      }`}
    >
      {children}
      {!compact && <span className="hidden min-[1820px]:inline">{label}</span>}
    </button>
  );
}

export function WorkspaceToggle({ compact = false }: { compact?: boolean }) {
  const view = useWorkspaceStore(s => s.view);
  const hubOn = view === 'hub';
  const hubAllowed = useHubWorkspaceEnabled();
  return (
    <div
      role="group"
      aria-label="Workspace"
      className="inline-flex h-[30px] shrink-0 items-center gap-0.5 rounded-fb border border-line/80 bg-surface-sunken/80 p-[2px] dark:border-white/10 dark:bg-white/[0.05]"
      data-testid="workspace-toggle"
    >
      <Item on={view === 'browser'} label="Browser" title="Browser: the reads (Esc from Plots)" testId="workspace-browser" compact={compact}
        onClick={() => setWorkspace('browser')}><Reads size={13} /></Item>
      {hubAllowed && <Item on={hubOn} label="Hub" title="Feature hub, full window (H)" testId="workspace-hub" compact={compact}
        onClick={() => toggleFeatureHub()}><FeatureHubIcon size={13} /></Item>}
      <Item on={view === 'plots'} label="Plots" title="Plots workspace (P)" testId="workspace-plots" compact={compact}
        onClick={() => setWorkspace(view === 'plots' ? 'browser' : 'plots')}><BarChart size={13} /></Item>
    </div>
  );
}
