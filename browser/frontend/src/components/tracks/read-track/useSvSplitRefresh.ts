import { useEffect } from 'react';
import { useBrowserStore } from '../../../stores/browserStore';
import { useReadActionsStore } from '../../../stores/readActionsStore';
import { refreshSvSplit, svSplitCohort } from '../../../utils/svAlleleSplit';
import { maxTerminalGapOf } from '../../../utils/readPolicyKey';
import { useWorkspaceSettingsKey } from '../../../features/variants/workspaceSettingsKey';

/**
 * An SV allele split survives pan/zoom within its locus (fb-n9-sv): when the
 * panel's view changes while the locus stays in it, the new view's reads are
 * classified and merged into the groups, so none of them is left out (a read
 * with no group would not be fetched: its id is outside the cohort filter).
 */
export function useSvSplitRefresh({ stateKey, datasetId, chrom, start, end, enabled }: {
  stateKey: string; datasetId: string; chrom: string; start: number; end: number; enabled: boolean;
}): void {
  const def = useBrowserStore(s => s.svSplits[stateKey]);
  const qcfail = useBrowserStore(s => Boolean(s.showQcFailReads));
  const duplicates = useBrowserStore(s => Boolean(s.showDuplicateReads));
  // (the panel's displayed cohort: a subset or Hide-read change reclassifies, so a read shown again gets its group)
  const hidden = useReadActionsStore(s => s.excludedReadIds);   // (dataset-wide: any panel's Hide read, #16)
  const panels = useBrowserStore(s => s.panels);
  // (the read filters in the cohort key: re-read when they change, G6 #8)
  // (Max gap too: its signalFilterUrl part is in the cohort key, and a change must re-render to see it; Codex 321 r1 #16)
  const filters = useBrowserStore(s => JSON.stringify([s.minFootprints, s.minFpQuality, s.spanningOnly, s.signalFilters, maxTerminalGapOf(s)]));
  const workspaceKey = useWorkspaceSettingsKey();
  const cohortKey = def ? svSplitCohort(stateKey, datasetId).key : '';
  void hidden; void panels; void filters; void workspaceKey;
  useEffect(() => {
    if (!enabled || !def || def.datasetId !== datasetId || def.chrom !== chrom) return;
    // Classified for this view (and duplicate setting) already.
    // (a split with no recorded cohort, restored from an older session, is classified again: G7 #3)
    const sameCohort = def.cohortKey === cohortKey;
    if (def.viewStart === start && def.viewEnd === end && Boolean(def.includeDuplicates) === duplicates && Boolean(def.includeQcFail) === qcfail && sameCohort) return;
    if (!(def.ref < end && def.end + 1 > start)) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      refreshSvSplit({ stateKey, datasetId, chrom, viewStart: start, viewEnd: end }, def, controller.signal)
        .catch(() => { /* the groups stay as they were */ });
    }, 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [enabled, def, stateKey, datasetId, chrom, start, end, duplicates, qcfail, cohortKey]);
}
