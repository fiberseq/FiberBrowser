import { useEffect, useRef } from 'react';
import { maxTerminalGapOf } from '../../../utils/readPolicyKey';
import { useBrowserStore } from '../../../stores/browserStore';
import { refreshSvSplit } from '../../../utils/svAlleleSplit';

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
  // The read filters the request carries (its URL: signalFilterUrl), Max gap included: a change reclassifies the
  // split (merge audit 63; 3.2.1's G6 #8 cohort key, ported for the filters).
  const filters = useBrowserStore(s => JSON.stringify([s.minFootprints, s.minFpQuality, s.spanningOnly, s.signalFilters, maxTerminalGapOf(s)]));
  // (the filters the shown split was classified under: a split made now is made under the current ones)
  const classifiedUnder = useRef(filters);
  if (!def) classifiedUnder.current = filters;
  useEffect(() => {
    if (!enabled || !def || def.datasetId !== datasetId || def.chrom !== chrom) return;
    // Classified for this view (and duplicate setting, and read filters) already.
    if (def.viewStart === start && def.viewEnd === end && Boolean(def.includeDuplicates) === duplicates && Boolean(def.includeQcFail) === qcfail
      && classifiedUnder.current === filters) return;
    if (!(def.ref < end && def.end + 1 > start)) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      const before = classifiedUnder.current;
      classifiedUnder.current = filters;      // (set as it starts: the split it stores is this request's)
      refreshSvSplit({ stateKey, datasetId, chrom, viewStart: start, viewEnd: end }, def, controller.signal)
        .catch(() => { if (classifiedUnder.current === filters) classifiedUnder.current = before; /* the groups stay as they were */ });
    }, 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [enabled, def, stateKey, datasetId, chrom, start, end, duplicates, qcfail, filters]);
}
