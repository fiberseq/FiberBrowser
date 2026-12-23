import type { BrowserState } from '../stores/browserStore';
import { readPolicyKeyOf } from './readPolicyKey';

const DEFAULT_ALL_READS_DISPLAY_CAP = 2_000;

/**
 * Shared display-sampling eligibility for read fetches and dynamic pan reassignment.
 * Mirrors backend `needs_direct_read_load` + `can_use_sampled_display` in
 * `browser/services/read_endpoint.py`: whenever the display track disables sampled
 * deep-BAM reads, dynamic pan reassignment must also request the full working set
 * so newly displayed reads do not stay unlabeled.
 */
export function displayDisablesSampling(
  s: Pick<
    BrowserState,
    | 'readDisplayMode'
    | 'enabledCigarTypes'
    | 'svMinLen'
    | 'fillSmallGaps'
    | 'fillGapSize'
    | 'showDuplicateReads'
    | 'showQcFailReads'
    | 'minFpQuality'
    | 'hideTerminalGaps'
    | 'terminalGapThreshold'
  >,
): boolean {
  if (s.readDisplayMode === 'all') return true;
  if (Object.values(s.enabledCigarTypes ?? {}).some(Boolean)) return true;
  if ((s.svMinLen ?? 50) < 50) return true;
  if (s.fillSmallGaps && (s.fillGapSize ?? 0) > 0) return true;
  if (s.showDuplicateReads || s.showQcFailReads) return true;
  if ((s.minFpQuality ?? 0) > 0) return true;
  if (s.hideTerminalGaps === false || (s.terminalGapThreshold ?? 500) !== 500) return true;
  return false;
}

export type DynamicFitCohortState = Pick<
  BrowserState,
  | 'readDisplayMode'
  | 'loadAllReads'
  | 'enabledCigarTypes'
  | 'svMinLen'
  | 'fillSmallGaps'
  | 'fillGapSize'
  | 'downsampleCount'
  | 'allReadsDisplayCap'
  | 'backgroundReadCap'
  | 'showDuplicateReads'
  | 'showQcFailReads'
  | 'minFootprints'
  | 'minFpQuality'
  | 'spanningOnly'
  | 'hideTerminalGaps'
  | 'terminalGapThreshold'
  | 'signalFilters'
  | 'datasets'
  | 'activeColormap'
>;

/**
 * Stable per-dataset digest of display-cohort & read-policy settings that change
 * which reads a root panel loads. Scoped to a single `datasetId`'s `loadAllReads`
 * flag so enabling "Load all" on dataset A never unlocks dataset B's saved fit.
 * Includes display caps (`downsampleCount`, `allReadsDisplayCap`) and `readPolicyKeyOf(s)`.
 */
export function dynamicFitCohortKey(
  s: DynamicFitCohortState,
  datasetId: string,
  pinnedReadIds: readonly string[],
): string {
  const mode = s.readDisplayMode || 'sample';
  return JSON.stringify([
    mode,
    Boolean(s.loadAllReads?.[datasetId]),
    pinnedReadIds,
    s.enabledCigarTypes ?? {},
    s.svMinLen ?? 50,
    Boolean(s.fillSmallGaps),
    s.fillGapSize ?? 0,
    mode === 'all' ? null : (s.downsampleCount ?? null),
    s.allReadsDisplayCap || DEFAULT_ALL_READS_DISPLAY_CAP,
    s.backgroundReadCap ?? null,
    readPolicyKeyOf(s),
  ]);
}
