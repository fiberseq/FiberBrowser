/**
 * The Clusters panel's "Fill from all reads" toggle (cluster refill, default on), its distance cutoff, and per panel
 * with hidden clusters the visible clusters' reads in the whole working set: "Cluster 3: 1,840 of 24,112 reads (all
 * shown)" / "Clusters 1, 3: showing 2,000 of 5,310 (24,112 reads)".
 */
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { refillRequestKey, refillSkipReason } from './useClusterRefill';
import { useReadActionsStore } from '../../stores/readActionsStore';
import type { HiddenReads } from '../../utils/panelDisplayScope';
import { refillIsCurrent, refillStatusText } from './clusterRefill';
import { panelTargetLabel } from '../../utils/clusterTargets';
import { useVisibleActivitiesWithId } from '../../hooks/useActivities';
import { activityText } from '../../stores/activityStore';

export function ClusterRefillControl() {
  const { enabled, maxDistance, setEnabled, setMaxDistance } = useBrowserStore(useShallow(s => ({
    enabled: s.clusterRefill, maxDistance: s.clusterRefillMaxDistance,
    setEnabled: s.setClusterRefill, setMaxDistance: s.setClusterRefillMaxDistance,
  })));
  const hidden = useReadActionsStore(s => s.excludedReadIds) as HiddenReads;
  const lines = useBrowserStore(useShallow(s => {
    const out: string[] = [];
    for (const [key, focus] of Object.entries(s.clusterFocus)) {
      const skipped = refillSkipReason(s, key);
      if (skipped) {
        const panel = s.panels.find(p => (p.stateKey ?? p.datasetId) === key);
        out.push(`${panel ? panelTargetLabel(s, panel).short : key}: ${skipped}`);
        continue;
      }
      const info = s.clusterRefillInfo[key];
      if (!focus?.size || !info) continue;
      const requestKey = refillRequestKey(s, key, hidden);
      const order = s.clusterOrder[key] ?? [];
      const visible = [...focus].sort((a, b) => {
        const ia = order.indexOf(a), ib = order.indexOf(b);
        return (ia < 0 ? 1e9 + a : ia) - (ib < 0 ? 1e9 + b : ib);
      });
      if (refillIsCurrent(info, requestKey, s.clusterAssignments[key])) {
        const panel = s.panels.find(p => (p.stateKey ?? p.datasetId) === key);
        const label = Object.keys(s.clusterFocus).filter(k => s.clusterFocus[k]?.size).length > 1 && panel
          ? `${panelTargetLabel(s, panel).short}: ` : '';
        out.push(label + refillStatusText(info, visible, s.readTrackStatus[key]?.displayed ?? 0));
      }
    }
    return out;
  }));
  // A pass running for 250 ms or more (its progress when the pass reports it): the same feedback as on the panel.
  // (Never in a figure capture, as all loading feedback.)
  const exporting = useBrowserStore(s => s.exportInProgress);
  const refill = useVisibleActivitiesWithId('m:refill:', 'refill')[0] ?? null;
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5 text-[11px] text-gray-600 dark:text-gray-300" data-testid="cluster-refill-row">
      <label className="inline-flex items-center gap-1"
        title="While clusters are hidden, assign every read in view (after the read filters) to these clusters, so the display fills with the visible clusters' reads from all reads, not only the reads that were clustered. A read clustered already keeps its cluster.">
        <input type="checkbox" checked={enabled} onChange={e => setEnabled(e.target.checked)} data-testid="cluster-refill-toggle" />
        Fill from all reads
      </label>
      {enabled && (
        <label className="inline-flex items-center gap-1" title="Reads farther than this from every cluster stay Unassigned: the mean squared difference between a read's features and its nearest cluster (0-1; for patterns, the share of peaks that differ). 1 keeps every read.">
          max distance
          <input type="number" min={0} max={1} step={0.05} value={maxDistance} data-testid="cluster-refill-max-distance"
            onChange={e => setMaxDistance(Number(e.target.value))}
            className="w-14 rounded border border-gray-300 bg-white px-1 py-0 text-[11px] dark:border-gray-600 dark:bg-gray-800" />
        </label>
      )}
      {enabled && refill && !exporting && <span data-testid="cluster-refill-busy" className="inline-flex items-center gap-1">
        <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-blue-500 motion-reduce:animate-none" aria-hidden="true" />
        {activityText(refill)}</span>}
      {enabled && lines.map(line => <span key={line} data-testid="cluster-refill-status">{line}</span>)}
    </span>
  );
}
