import { useMemo } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../stores/browserStore';
import { useReadActionsStore } from '../stores/readActionsStore';
import { useSplitPanelStore } from '../stores/splitPanelStore';
import { panelDisplayScope, type PanelScope } from '../utils/panelDisplayScope';

/** The reads each of these panels shows (utils/panelDisplayScope.ts), kept current with the stores they come from. */
export function usePanelDisplayScopes(keys: string[], opts: { withFocus?: boolean } = {}): Record<string, PanelScope> {
  const st = useBrowserStore(useShallow(s => ({
    panels: s.panels, chrom: s.chrom, start: s.start, end: s.end, filteredReadIds: s.filteredReadIds,
    clusterFocus: s.clusterFocus, clusterAssignments: s.clusterAssignments, jupyterReadFilter: s.jupyterReadFilter,
    clusterTreeNodes: s.clusterTreeNodes, activeClusterTreeNodeId: s.activeClusterTreeNodeId,
    activeReadKeys: s.activeReadKeys,
  })));
  const hidden = useReadActionsStore(s => s.excludedReadIds);
  const split = useSplitPanelStore(s => s.reads);
  const keyList = keys.join('\u0000');
  const withFocus = opts.withFocus;
  return useMemo(() => Object.fromEntries(keys.map(k => [k, panelDisplayScope(st, hidden, k, { withFocus })])),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [keyList, st, hidden, split, withFocus]);
}
