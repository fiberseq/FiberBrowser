/**
 * The feature hub (DESIGN §6; 3.2 shell: HubShell.tsx): every feature set in one list — fiberhmm-scan modules (opened
 * or run here), Find classes, NFR runs, SVs, peaks, live-lift Differences — with a comparison column per dataset (and
 * per haplotype), hits in view with row expansion and navigation, and "Use as" anchors, cluster regions or a read
 * filter; Combinations, Associate and Overlay as its other tabs (tabRegistry.ts).
 */
import { createContext, useContext } from 'react';
import { toggleFeatureHub, useWorkspaceStore } from '../plots/workspace';
import { useHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import type { AnalysisPanelProps } from '../../plugins/types';
import { HubShell } from './HubShell';

/** Set by the full-window hub workspace (features/plots/HubWorkspace): the panel body renders there. */
export const HubWorkspaceContext = createContext(false);

/**
 * The hub: docked beside the reads (the "find" side, with "Open in Hub" to go full window) or full window in the hub
 * workspace. While the workspace shows it, the docked copy says so instead of running a second copy.
 */
export function FeatureHubPanel(props: AnalysisPanelProps) {
  const inWorkspace = useContext(HubWorkspaceContext);
  const hubWorkspace = useWorkspaceStore(s => s.view === 'hub');
  const hubAllowed = useHubWorkspaceEnabled();
  if (!inWorkspace && hubWorkspace) {
    return <div className="p-3 text-[12px] text-gray-500" data-testid="hub-docked-placeholder">The Feature hub is open full window (Esc goes back).</div>;
  }
  return (
    <div className="flex h-full min-h-0 flex-col">
      {!inWorkspace && hubAllowed && (
        <div className="flex shrink-0 justify-end px-2 pt-1">
          <button type="button" data-testid="hub-open-full-window" onClick={() => toggleFeatureHub()} title="Open the Feature hub full window (H)"
            className="rounded border border-indigo-200 bg-white px-1.5 py-0.5 text-[11px] font-medium text-indigo-800 hover:bg-indigo-50 dark:border-indigo-900/60 dark:bg-transparent dark:text-indigo-200 dark:hover:bg-indigo-950/40">
            Open in Hub ⤢
          </button>
        </div>
      )}
      <div className="min-h-0 flex-1"><HubShell isFullView={props.isFullView} inWorkspace={inWorkspace} /></div>
    </div>
  );
}
