/**
 * Clusters › Differences keeps its per-cluster view and links to the hub's Compare › Differential (owner default Q4,
 * HUB_32 P5): "Compare in the hub's Differential" opens that tab grouped by cluster, preset to the two clusters picked
 * here when exactly two are picked (A = the first, B = the second). Hidden with the hub workspace flag off (the tab is
 * full-window only).
 */
import { useHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { openDifferentialInHub } from './hubCompare';

/** The hub Differential's preset for clusters picked in a cluster view (null compareAB: its own default pair). */
export function clusterDiffPreset(pickKeys: readonly string[], picked: ReadonlySet<number> | readonly number[]): { groupBy: 'cluster'; compareAB: [string, string] | null } {
  const ids = [...picked].sort((a, b) => a - b);
  const key = pickKeys[0];
  return { groupBy: 'cluster', compareAB: key && ids.length === 2 ? [`${key}|${ids[0]}`, `${key}|${ids[1]}`] : null };
}

export function HubDifferentialLink({ pickKeys, picked, testId = 'differences-open-hub' }: {
  pickKeys: readonly string[]; picked: ReadonlySet<number> | readonly number[]; testId?: string;
}) {
  const on = useHubWorkspaceEnabled();
  if (!on) return null;
  const preset = clusterDiffPreset(pickKeys, picked);
  return (
    <button type="button" data-testid={testId} className="text-[11px] text-indigo-700 hover:underline dark:text-indigo-300"
      title={preset.compareAB ? 'One test per feature between the two picked clusters, in the Feature hub' : 'One test per feature between two clusters, in the Feature hub (pick two here to preset them)'}
      onClick={() => { openDifferentialInHub(preset); }}>
      Compare two clusters in the hub's Differential ⤢
    </button>
  );
}
