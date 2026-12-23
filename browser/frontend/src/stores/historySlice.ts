import { serializeSplitReads } from './splitPanelStore';
import { useReadActionsStore } from './readActionsStore';
import { clampRefillDistance, DEFAULT_CLUSTER_REFILL_MAX_DISTANCE, fitAssignments } from '../features/clusterRefill/clusterRefill';
import { normalizeClusterViewSettings, type ClusterViewSettings } from '../utils/clusterViewSettings';
import { dualWriteFrontend, restoreHubOnly } from '../features/hub/migration';
import { normalizeSvConflictOptions, type SvConflictOptions } from '../utils/svConflicts';
import { validateMatchedState } from '../utils/matchedRegions';
import { normalizeSignalFilters } from '../utils/signalFilters';
import { normalizeSvCarrierEvidence, normalizeClusterGroupLabels, normalizeSvSplits } from './svSlice';
import { restoreDifferencesSession, restoreHistoricalMembership, legacySplitDefinitions, type DifferencesSession } from '../features/differences/session';
import '../features/differences/persistence';
import { clampMinSvLen, SV_MIN_LEN_DEFAULT, clampMinSvSupport, SV_MIN_SUPPORT_DEFAULT, clampMinSvVaf, SV_MIN_VAF_DEFAULT } from '../components/tracks/read-track/svDrawing';
import { normalizeFeatureRefs } from './featureStore';
import { normalizePinnedMotifs } from '../utils/pinnedMotifs';
import { clampMotifP, normalizeCustomMotifs, normalizeScoreMode } from '../utils/motifSettings';
import { refreshFreeKeys, restoreExtensions, serializeExtensions } from './storeExtensions';
import type { BrowserState } from './browserStore';
import type { CatalogEntry, CompositeTrack } from '../types/dataset';
import type { ClusterMetricCohort, ClusterWindowPeaks } from '../types/clustering';
import type { SavedTrack } from './savedTracksSlice';
import type { ReadFilterSource } from './clusterSlice';
import { toArray, toSet } from './hydration';
import { migrateSitePanels } from './siteLock';
import { migratePanelTracks } from './utils';
import { migrateFindIfOn } from '../features/hub/hubMigration';
import { canonicalPanelType, migratePanelAliases, migrateSavedState } from '../plugins/registry';
import { applyCoaccSettings, serializeCoaccSettings, type SerializedCoaccSettings } from './coaccStore';
import { applyExcludedReads, applyPinnedReads, serializeExcludedReads } from './readActionsStore';
import { migrateColormap, normalizeAnalysisFilterRules, normalizeAnalysisSortRules, normalizeClusterFeatureRules, normalizeFootprintGroups, normalizeTranscriptionStateFilters } from './utils';
import { normalizeAnnotationLayer, normalizeLayerToggleMap } from '../utils/layerAliases';
import { getBrowserPerformanceProfile } from '../utils/performanceProfile';
import { trimHistory } from '../utils/historyBudget';
import { normalizeHighlights } from './highlightSlice';
import { DEFAULT_CLASS_REGION_MODE, isClassRegionMode } from '../utils/classRegion';
import { normalizeMergeLog } from './clusterMergeLog';
import { isMergeStrategy } from '../utils/mergeStrategies';
import { sessionPackMarker, withoutMissingPackState, type SessionPacks } from '../api/sessionPacks';
import { DEFAULT_MIN_FOOTPRINTS, normalizeMinFootprintsRelaxed } from './uiSlice';
import { sequenceDigestFor, stampReference } from '../utils/regionReference';
import type { CaptureRegion } from '../types/capture';

/** Merge similar clusters' settings from a step or session (absent in older ones: left as they are). */
export function restoredMergeSettings(s: {
  mergeMinFraction?: unknown; mergeMaxSimilarity?: unknown; mergeStrategy?: unknown; mergeThresholds?: unknown;
}): Partial<Pick<BrowserState, 'mergeMinFraction' | 'mergeMaxSimilarity' | 'mergeStrategy' | 'mergeThresholds'>> {
  const out: Partial<Pick<BrowserState, 'mergeMinFraction' | 'mergeMaxSimilarity' | 'mergeStrategy' | 'mergeThresholds'>> = {};
  if (typeof s.mergeMinFraction === 'number' && Number.isFinite(s.mergeMinFraction)) out.mergeMinFraction = s.mergeMinFraction;
  if (typeof s.mergeMaxSimilarity === 'number' && Number.isFinite(s.mergeMaxSimilarity)) out.mergeMaxSimilarity = s.mergeMaxSimilarity;
  if (isMergeStrategy(s.mergeStrategy)) out.mergeStrategy = s.mergeStrategy;
  if (s.mergeThresholds && typeof s.mergeThresholds === 'object' && !Array.isArray(s.mergeThresholds)) {
    out.mergeThresholds = Object.fromEntries(Object.entries(s.mergeThresholds as Record<string, unknown>)
      .filter(([k, v]) => isMergeStrategy(k) && typeof v === 'number' && Number.isFinite(v)));
  }
  return out;
}

// ============================================================
// HISTORY SLICE — Undo/Redo with labeled snapshots
// ============================================================

function stripCatalogTrackIndices(entries: CatalogEntry[] | undefined): CatalogEntry[] | undefined {
  return entries?.map(entry => {
    const { trackIndex: _trackIndex, ...rest } = entry;
    return rest as CatalogEntry;
  });
}

/** A labeled snapshot of restorable state. */
export interface Snapshot {
  label: string;
  timestamp: number;
  state: SerializedState;
  kind?: SnapshotKind;
  coalesceKey?: string;
  /** This step closed these datasets: undoing it reopens them from their files, redoing closes them again. */
  closedDatasets?: SerializedDataset[];
  /** This step created these datasets (e.g. cluster pop-outs): undoing it closes them, redoing restores them. */
  createdDatasets?: SerializedDataset[];
  /** Unique per recorded step (a coalesced step gets a new one): lets a late effect fold into exactly its step. */
  id?: number;
  /** A "Before …" checkpoint (seedHistoryBaseline), never a step a late correction may rewrite. */
  baseline?: boolean;
}

let snapshotSeq = 0;
/** The id the most recently recorded step got (0: none yet). */
export const lastSnapshotId = () => snapshotSeq;

type SnapshotOptions = {
  kind?: SnapshotKind; coalesceKey?: string; coalesceMs?: number; closedDatasets?: SerializedDataset[];
  createdDatasets?: SerializedDataset[];
  /** A step the user took (a panel's pan), not an effect echoing a restore: recorded even just after Undo. */
  explicit?: boolean;
};

export interface CommandHistoryActionRecord {
  id: string;
  type: string;
  summary: string;
  status: 'pending' | 'success' | 'error' | 'skipped';
  payload: unknown;
  apiEquivalent?: {
    method?: string;
    path?: string;
    body?: unknown;
    note?: string;
  };
  message?: string;
  response?: unknown;
  timestamp: number;
}

export interface CommandHistoryEntry {
  id: string;
  text: string;
  planner?: string;
  summary?: string;
  trace?: string[];
  debug?: unknown;
  status: 'planned' | 'running' | 'success' | 'error';
  warnings?: string[];
  actions: CommandHistoryActionRecord[];
  messages?: string[];
  error?: string;
  timestamp: number;
  completedAt?: number;
}

export type SnapshotKind =
  | 'navigation'
  | 'clustering'
  | 'sorting'
  | 'filtering'
  | 'labeling'
  | 'session'
  | 'layout'
  | 'view'
  | 'analysis'
  | 'other';

/** A baseline is a fixed undo point: the result pushed right after it
 * (same kind, within the coalescing window) must not replace it. */
let baselineCounter = 0;
const baselineKey = () => `baseline-${++baselineCounter}`;
const isBaselineKey = (key?: string) => Boolean(key?.startsWith('baseline-'));

/**
 * Display preferences kept in snapshots for sessions and crash recovery, but
 * not part of undo: Undo of a zoom must not flip the theme or the UI size.
 */
export const HISTORY_PREFERENCE_FIELDS = ['darkMode', 'uiScale'] as const;

/** The snapshot fields undo/redo compare and restore (preferences left out). */
function historyComparable(state: SerializedState): Partial<SerializedState> {
  const out: Partial<SerializedState> = { ...state };
  for (const field of HISTORY_PREFERENCE_FIELDS) delete out[field];
  return out;
}

/** Same restorable state, ignoring display preferences (theme, UI size). */
export function sameHistoryState(a: SerializedState | undefined | null, b: SerializedState | undefined | null): boolean {
  if (!a || !b) return a === b;
  try {
    return JSON.stringify(historyComparable(a)) === JSON.stringify(historyComparable(b));
  } catch {
    return false;
  }
}

/**
 * Just after an undo/redo/jump (1.5 s), a push that only echoes the restore
 * (effects re-pushing the restored state, a navigation effect) is dropped so
 * redo survives; a real change still records and branches (dropping redo).
 */
function echoesRestore(state: BrowserState, snapshotState: SerializedState, kind: SnapshotKind, explicit = false): boolean {
  if (!(state._historyPaused || Date.now() - state._lastRestoreTime < 1500)) return false;
  if (state._historyPaused) return true;
  const current = state._historyStack[state._historyPointer];
  // An import without history still needs its first checkpoint, even during
  // the restore window: with no current snapshot, there is nothing to echo.
  if (!current) return false;
  if (kind === 'navigation' && !explicit) return true;
  try {
    return JSON.stringify(historyComparable(current.state)) === JSON.stringify(historyComparable(snapshotState));
  } catch {
    return true;
  }
}

/**
 * What only automatic work writes after a step (the peak auto-scan of a new
 * view): the scanned rules' peaks. A change in them alone belongs to the step
 * that caused it, not to an undo step of its own (audit M8: every panel step
 * took two Undos, the first only reverting the re-scanned peaks). Peaks the
 * user drew (the custom rule's) are not derived: they keep their checkpoint.
 */
function withoutDerivedPeaks(x: SerializedState): Record<string, unknown> {
  const out = historyComparable(x) as Record<string, unknown>;
  const custom = new Set(((x.peakRules ?? []) as Array<{ id: string; source?: string }>).filter(r => (r.source === 'custom' || r.source === 'matched')).map(r => r.id));
  const kept = Object.fromEntries(Object.entries(x.peaksByRule ?? {}).filter(([ruleId]) => custom.has(ruleId)));
  out.peaksByRule = kept;
  return out;
}

/** `a` and `b` differ, if at all, only in automatically scanned peaks (and display preferences). */
export function onlyDerivedHistoryChange(a: SerializedState, b: SerializedState): boolean {
  const strip = withoutDerivedPeaks;
  try {
    return JSON.stringify(strip(a)) === JSON.stringify(strip(b));
  } catch {
    return false;
  }
}

export function seedHistoryBaseline(
  state: Pick<BrowserState, '_historyStack' | 'pushSnapshot'> & Partial<Pick<BrowserState, '_historyPointer' | 'foldIntoCurrentSnapshot'>>,
  label: string,
  kind: SnapshotKind,
): void {
  const stack = state._historyStack ?? [];
  if (stack.length === 0) {
    state.pushSnapshot?.(label, { kind, coalesceKey: baselineKey() });
    return;
  }
  // Also checkpoint when things changed since the last snapshot (peaks
  // selected, a filter typed, say), so undoing the next action returns here
  // rather than to an older state. Peaks re-scanned for the view the last
  // step went to are part of that step: they update it in place.
  const current = stack[state._historyPointer ?? stack.length - 1];
  try {
    const now = serializeState(state as unknown as BrowserState);
    if (current && sameHistoryState(now, current.state)) return;
    if (current && state.foldIntoCurrentSnapshot && (now.selectedPeaks?.length ?? 0) === 0
      && onlyDerivedHistoryChange(now, current.state)) {
      state.foldIntoCurrentSnapshot(now);
      return;
    }
    state.pushSnapshot?.(label, { kind, coalesceKey: baselineKey() });
  } catch {
    // A partial state (tests, early startup) cannot be compared; skip.
  }
}

/**
 * Serialized state — all user-restorable fields with Sets converted to arrays.
 * Excludes transient/server-derived fields (loading, genes, firePeaks, etc.).
 */
/** Minimal dataset info stored in snapshots for crash recovery. */
export interface SerializedDataset {
  molecule_groups?: [string, string][];
  /** A native dataset's joint dedup policy over its molecule groups (only when not 'off'). */
  joint_dedup?: 'off' | 'by_molecule';
  id: string;
  label: string;
  paths: string[];
  source_identity?: string;
  color: string;
  data_type: string;
  layer_type?: string | null;
  available_layers?: Record<string, boolean>;
  derived_layers?: Record<string, unknown>;
  /** Whether the dataset carries FiberHMM signal-tag metadata (for signalFilters policy key). */
  signal_tags?: boolean;
  /** A dataset closed while it had a reference of its own (services/panel_genomes.py): given back on reopen. */
  reference?: ClosedDatasetReference;
  /** A live-lift dataset's map, haplotypes and settings: reopened through the lift route, never as a plain BAM. */
  live_lift?: { manifest: string; haplotypes: string[]; settings: Record<string, unknown> };
  /** Cluster pop-out provenance (reopened via /api/datasets/read_pool/restore, never as scratch BAM paths). */
  read_pool?: import('../types/dataset').ReadPoolDescriptor;
  /** Canonical membership payload captured for undo/redo of pop-out creation or closure. */
  read_pool_payload?: {
    members: string[];
    starting_members?: string[];
    fit_members?: string[];
    windows?: import('../types/dataset').ReadPoolOrigin[];
    admissions?: Array<{ members: string[]; windows: import('../types/dataset').ReadPoolOrigin[]; policy: Record<string, unknown> }>;
    source_policy?: Record<string, unknown>;
    source_fingerprints?: Array<Record<string, unknown>>;
  };
}

/** A dataset's own reference as Undo gives it back (POST /api/panel_genomes/attach). */
export interface ClosedDatasetReference {
  /** Its key then (contigs-only references are keyed by dataset id, so a reopen may get another). */
  key: string;
  source: { genome_id?: string; fasta_path?: string; gtf_path?: string; contigs?: boolean };
}

export interface SerializedState {
  // The plugin packs that wrote parts of this state (api/sessionPacks.ts).
  packs?: SessionPacks;
  // Datasets (for crash recovery — paths needed to reload on backend)
  datasets?: SerializedDataset[];
  // Reference genome
  currentGenome?: string | null;
  fastaPath?: string | null;
  /** Durable content+index SHA-256 digest of the loaded FASTA at snapshot time (R15-H07). */
  referenceSequenceDigest?: string | null;
  /** Completed cluster refill membership for exact crash recovery (R15-H08). */
  savedClusterRefills?: Record<string, unknown>;
  /** True when snapshot was taken while a cluster refill was still pending (ineligible for exact recovery, R15-H08). */
  incompleteRefillPending?: boolean;
  /** The reference collection when several FASTA/annotation pairs were loaded together (first = fastaPath). */
  referencePairs?: Array<{ fasta: string; annotation: string | null }> | null;
  /** Genomes declared for custom FASTAs (motif species, TE library): kept by the autosave, put back on Reopen. */
  genomeDeclarations?: Array<{ fasta_path: string; genome: string }>;
  // Primer config
  primerConfigBlastDb?: string | null;
  primerSavedPrimers?: unknown[];

  // Viewport
  chrom: string;
  start: number;
  end: number;
  isReversed: boolean;
  showRelativeCoords: boolean;
  relativeTSS: number | null;
  /** The gene TSS-relative coordinates are about (its strand sets the axis signs). */
  relativeGene?: unknown;

  // Clustering
  selectedPeaks: number[]; // Set → array
  /** Clusters picked for merging/subclustering, per panel key (Set → array). */
  selectedClusters?: Record<string, number[]>;
  peakModes: Record<number, string>;
  clusterK: number;
  clusterResolution?: number;
  clusterMethod: string;
  /** One cluster order in every panel ('shared', the default) or each panel its own (stores/sharedClusterOrder.ts). */
  clusterOrderScope?: 'shared' | 'per-panel';
  clusterPeakMode?: string;
  clusterFeatureRules?: unknown[];
  analysisSortRules?: unknown[];
  analysisFilterRules?: unknown[];
  clusterAssignments: Record<string, Record<string, number>>;
  /** SV allele splits, per state key (stores/svSlice.ts); absent in older snapshots. */
  svSplits?: Record<string, unknown>;
  differencesSession?: DifferencesSession;
  svCarrierEvidence?: Record<string, unknown>;
  /** Names a group source gave cluster ids, per state key; absent in older snapshots. */
  clusterGroupLabels?: Record<string, Record<number, string>>;
  /** SV display settings (fb-n9-sv); absent in older snapshots. */
  svDisplayEnabled?: boolean;
  svMinLen?: number;
  svMinSupport?: number;
  svMinVaf?: number;
  svConflictOptions?: SvConflictOptions;
  /** Retired (fb-n11-tracks): the SV summary is a track row; a true here restores it at its smallest height. */
  svTrackCollapsed?: boolean;
  clusterOrder: Record<string, number[]>;
  /** The fit each panel's cluster numbers come from (stores/sharedClusterOrder.ts); absent before 3.1.4. */
  clusterLabelSpace?: Record<string, string>;
  clusterPatterns: Record<number, number[]>;
  clusterCentroids?: Record<number, number[]>;
  clusterPeakWidths?: number[];
  /** The model's fit (label space) and the features it was fitted on (3.1.4+; older snapshots: none). */
  clusterModelLabelSpace?: string | null;
  clusterModelSignature?: string | null;
  clusterModelFitKeys?: string[] | null;
  /** The fit's molecule metric cohort, with its patterns or centroids (older snapshots: none). */
  clusterMetricCohort?: ClusterMetricCohort;
  clusterPeakRegions: Array<{ start: number; end: number; mode?: string }>;
  /** A run over panels at several loci: each panel's own matched peaks and view (older saves: none). */
  clusterMatchedRun?: import('../utils/clusterMatchedRun').ClusterMatchedRun | null;
  clusterWindowPeaks?: ClusterWindowPeaks | null;
  dynamicClustering: boolean;
  dynamicOverlapMode?: 'conservative' | 'aggressive';
  clusterRefill?: boolean;
  clusterRefillMaxDistance?: number;
  clusterTreeNodes?: Record<string, unknown>;
  clusterTreeRootIds?: string[];
  activeClusterTreeNodeId?: string | null;
  readSortOrder: Record<string, string[]>;
  subnucleosomalThreshold: number;
  accessibilityThreshold: number;
  /** Merge similar clusters' settings (older saves: none, the defaults). */
  /** Cluster views: metaprofile channels, map colour and features (older saves: none, the defaults). */
  clusterViewSettings?: ClusterViewSettings;
  mergeMinFraction?: number;
  mergeMaxSimilarity?: number;
  mergeStrategy?: string;
  mergeThresholds?: Record<string, number>;
  /** The merges since the last clustering, for Unmerge (stores/clusterMergeLog.ts; older saves: none). */
  clusterMergeLog?: unknown;

  // Filtering
  filteredReadIds: Record<string, string[] | null>; // Set → array
  readFilterSources?: Record<string, ReadFilterSource | null>;
  /** Reads hidden with "Exclude selected", per state key (stores/readActionsStore.ts); absent in older snapshots. */
  excludedReadIds?: Record<string, string[]>;
  pinnedReadIds?: string[];
  browserPerformanceTier?: 'low' | 'standard' | 'high';
  clusterFocus: Record<string, number[] | null>; // Set → array
  readStateDetails: Record<string, Record<string, unknown>>;
  transcriptionStateFilters: {
    pause?: boolean;
    pic?: boolean;
    elongating?: number | null;
    elongating_max?: number | null;
  };

  // Peaks/genes — rule-based system
  peakRules?: unknown[];
  peaksByRule?: Record<string, unknown[]>;  // Custom peaks, or all peaks when locked
  peaksLocked?: boolean;
  selectedGenes: unknown[];
  // Legacy compat (old sessions before peak rules)
  customPeaks?: unknown[];
  additionalPeaks?: unknown[];

  // UI settings
  viewMode: string;
  sortMode: string;
  /** The Sort selector's last applied choice; absent in older snapshots. */
  sortSelection?: string | null;
  filterMode: string;
  spanningOnly: boolean;
  downsampleCount: number | null;
  readDisplayMode?: 'sample' | 'all';
  loadAllReads?: Record<string, boolean>;
  allReadsDisplayCap?: number;
  backgroundReadCap?: number | null;
  clusterPreparationCount?: number | null;
  clusterPreparationSamples?: Record<string, import('../types').ClusterPreparationSample>;
  analysisSampleCount?: number | null;
  analysisSampleSeed?: string;
  /** Which region Find classes analyses (utils/classRegion.ts); absent in older snapshots. */
  classRegionMode?: string;
  enabledModTypes: Record<string, boolean>;
  /** Retired (the default metaprofile follows the layers); present in older snapshots, ignored. */
  enabledMetaProfiles?: Record<string, boolean>;
  cachedLayerTypes?: Record<string, boolean>;
  legacyLayerInference?: boolean;
  legacyNucMinSize?: number;
  clickTargetLayer?: string | null;
  footprintAnalysisLayer?: string | null;
  fillSmallGaps: boolean;
  fillGapSize: number;
  hideTerminalGaps: boolean;
  terminalGapThreshold: number;
  /** Older saves predate it: read as on (the default). */
  hideShortEndFootprints?: boolean;
  minFpQuality: number;
  minFootprints: number;
  /** Min footprints is the untouched default (it may turn itself off); older saves: false. */
  minFootprintsAuto?: boolean;
  /** The auto-relax cutoff (hidden reads); older saves: 10. */
  minFootprintsAutoRelaxMin?: number;
  /** 0 was set by the automatic relax; older saves: whether their notice was a relax to 0. */
  minFootprintsAutoRelaxed?: boolean;
  /** The threshold "All reads, including uncalled" returns to; older saves: the saved threshold (or the default). */
  minFootprintsBeforeAllReads?: number;
  /** Auto-relax lowered the default; older saves: none. */
  minFootprintsRelaxed?: import('./uiSlice').MinFootprintsRelaxed | null;
  /** Auto-relax on; older saves: on. */
  minFootprintsAutoRelax?: boolean;
  signalFilters?: import('../utils/signalFilters').SignalFilters;
  showDuplicateReads?: boolean;
  showQcFailReads?: boolean;
  enabledCigarTypes: { mismatches: boolean; insertions: boolean; deletions: boolean };
  darkMode: boolean;
  peakSettings: {
    smoothWidth: number;
    thresholdStrong: number;
    thresholdMedium: number;
    thresholdWeak: number;
    thresholdRare: number;
  };
  activeColormap: unknown;
  showHiddenTrackStrip?: boolean;
  fillReadHeight: boolean;
  readSeparatorMode?: 'auto' | 'fixed' | 'off';
  readSeparatorMinHeight?: number;
  readSeparatorWidth?: number;
  showReadTooltip: boolean;
  showCoverageHistogram: boolean;
  maxRegionForReads: number;
  motifThreshold: number;
  sessionName: string;
  uiScale: number;
  readRowHeight: number | 'auto';
  readScrollOffsets?: Record<string, number>;
  showGenomeOverview?: boolean;
  publicMode?: boolean;

  // Panels
  panels: unknown[];
  fullViewPanelId: string | null;
  /** "Each panel navigates" or linked (fb-r2-genomes); absent in older snapshots. */
  navigationMode?: 'linked' | 'perPanel';
  editMode: boolean;
  navigatorRegions?: unknown[];
  /** Highlighted regions (stores/highlightSlice.ts); absent in older snapshots. */
  highlights?: unknown[];
  /** The Projection map (autosave only, not undo snapshots: utils/projectionExport projectionForSave). */
  readProjection?: unknown;
  /** Autosave only: the Plots Gallery (features/plots/gallery; sessions carry it as frontend.plotsGallery). */
  plotsGallery?: unknown;
  /** Autosave only: the open meta-locus (features/metaLocus metaLocusSessionPayload; sessions carry it as
   *  frontend.metaLocus), so a recovery after a restart reopens its pool. */
  metaLocus?: unknown;

  // Selection
  selectedReadIds: Record<string, string[]>; // Set → array
  selectedDatasets: string[]; // Set → array
  selectedFootprints: unknown[];
  footprintGroups: unknown[];
  footprintCrossHighlight: boolean;

  // Saved clusters cart
  savedClusters?: unknown[];

  // Selected features (stores/featureStore.ts); absent in older snapshots and sessions
  selectedFeatures?: unknown[];
  // Pinned key-factor motifs per species (the motif views); absent: keep the local preference
  pinnedMotifs?: Record<string, string[]>;
  // Motif scoring (every motif view); absent in sessions before the p / % toggle: those restore in relative mode
  motifScoreMode?: string;
  motifPValue?: number;
  customMotifs?: unknown[];
  // Plugin packs' state (stores/storeExtensions.ts) is saved under its own keys beside these.

  // Capture regions cart
  captureRegions?: unknown[];
  capturePadding?: number;

  // Strip visibility
  hiddenStripPanels?: string[]; // Set → array

  // Row layout
  collapsedRows?: number[];       // Set → array
  analysisStripCollapsed?: boolean;
  /** Co-occupancy: the saved footprints to cluster by, per locus. */
  cooccClusterSelections?: Array<{ chrom: string; start: number; end: number; groupIds: string[] }>;

  // Track catalog + cart (v3 schema)
  catalog?: CatalogEntry[];
  compositeTracks?: CompositeTrack[];
  // Saved track presets (v3 schema). Library of cart-track templates the
  // user can re-add to the cart later.
  savedTracks?: SavedTrack[];

  // Sidecar analysis-track settings.
  coaccSettings?: SerializedCoaccSettings;

  // Natural-language command history for reproducibility/export.
  commandHistory?: CommandHistoryEntry[];
}

// ============================================================
// HISTORY SLICE — Interface
// ============================================================

export interface HistorySlice {
  _historyStack: Snapshot[];
  _historyPointer: number; // Index into _historyStack, -1 = no snapshots
  _maxHistorySize: number;
  _historyPaused: boolean; // Legacy (kept for compat), prefer _lastRestoreTime
  _lastRestoreTime: number; // Timestamp of last undo/redo/jump — pushSnapshot suppressed within 1.5s
  commandHistory: CommandHistoryEntry[];

  pushSnapshot: (label: string, options?: SnapshotOptions) => void;
  /** Datasets being reopened by an undo (their labels), for the toolbar's status. */
  reopeningDatasets: string[];
  /** Apply the current history step again, with dataset ids renamed (after an undo reopened a dataset). */
  /** Rename dataset ids in every history step (a reopened dataset came back under another id).
   *  Returns the renames made, including those that moved other datasets out of the way. */
  remapHistoryDatasetIds: (idMap: Record<string, string>) => Record<string, string>;
  reapplyCurrentSnapshot: () => void;
  /**
   * The current step's saved state becomes `snapshotState` (its label, time
   * and place stay): derived data computed after the step (re-scanned peaks)
   * joins it rather than making an undo step of its own. Not while history is paused.
   */
  foldIntoCurrentSnapshot: (snapshotState: SerializedState) => void;
  /**
   * The saved states of the steps `ids` (their labels, times and places stay) become what `update` returns: a late
   * result that belongs to a step recorded before others that left it alone (a source view's exact remap across the
   * next source views' reveals) joins each of them. Not while history is paused.
   */
  rewriteSnapshots: (ids: number[], update: (snapshotState: SerializedState) => SerializedState) => void;
  pushSerializedSnapshot: (label: string, snapshotState: SerializedState, options?: { kind?: SnapshotKind; coalesceKey?: string; coalesceMs?: number }) => void;
  undo: () => void;
  redo: () => void;
  canUndo: () => boolean;
  canRedo: () => boolean;
  getHistoryLabels: () => Array<{ label: string; timestamp: number; isCurrent: boolean; kind: SnapshotKind }>;
  restoreSnapshot: (index: number, options?: { restoreViewport?: boolean }) => void;
  jumpToSnapshot: (index: number) => void;
  clearHistory: () => void;
  addCommandHistoryEntry: (entry: CommandHistoryEntry) => void;
  updateCommandHistoryEntry: (id: string, updates: Partial<CommandHistoryEntry>) => void;
  clearCommandHistory: () => void;
}

// ============================================================
// Serialization helpers
// ============================================================

function serializeSet<T>(s: Set<T> | T[] | undefined): T[] {
  return toArray<T>(s);
}

function serializeSetRecord<K extends string>(
  rec: Record<K, Set<unknown> | null> | undefined,
): Record<K, unknown[] | null> {
  if (!rec) return {} as Record<K, unknown[] | null>;
  const out = {} as Record<K, unknown[] | null>;
  for (const [k, v] of Object.entries(rec) as Array<[K, Set<unknown> | null]>) {
    out[k] = v ? toArray(v) : null;
  }
  return out;
}

const COALESCED_KINDS = new Set<SnapshotKind>(['sorting', 'filtering']);

function inferSnapshotKind(label: string): SnapshotKind {
  const lower = label.toLowerCase();
  if (lower.includes('reset view')) return 'view';
  if (lower.startsWith('navigate') || lower.includes('view')) return 'navigation';
  if (lower.startsWith('cluster') || lower.includes('autocull')) return 'clustering';
  if (lower.startsWith('sort')) return 'sorting';
  if (lower.includes('label') || lower.includes('colormap') || lower.includes('background') || lower.includes('opacity') || lower.includes('smoothing')) return 'labeling';
  if (lower.includes('filter')) return 'filtering';
  if (lower.includes('session') || lower.includes('import')) return 'session';
  if (lower.includes('panel') || lower.includes('layout') || lower.includes('link') || lower.includes('unlink')) return 'layout';
  if (lower.includes('peak') || lower.includes('capture') || lower.includes('primer')) return 'analysis';
  return 'other';
}

function coalesceKeyFor(kind: SnapshotKind, explicit?: string): string | undefined {
  if (explicit) return explicit;
  return COALESCED_KINDS.has(kind) ? kind : undefined;
}

/** A dataset as snapshots keep it: enough to open it again from its files. */
export function serializeDataset(d: any): SerializedDataset {
  return {
    id: d.id,
    label: d.label,
    paths: d.paths || (d.path ? [d.path] : []),
    ...(d.source_identity ? { source_identity: d.source_identity } : {}),
    ...(d.molecule_groups ? { molecule_groups: d.molecule_groups.map((p: [string, string]) => [p[0], p[1]] as [string, string]) } : {}),
    ...(d.joint_dedup && d.joint_dedup !== 'off' ? { joint_dedup: d.joint_dedup } : {}),
    color: d.color,
    data_type: d.data_type,
    layer_type: d.layer_type ?? null,
    available_layers: d.available_layers ?? {},
    derived_layers: d.derived_layers ?? {},
    signal_tags: d.signal_tags === true,
    ...(d.live_lift ? { live_lift: { manifest: d.live_lift.manifest, haplotypes: d.live_lift.haplotypes,
      settings: d.live_lift.settings } } : {}),
    ...(d.read_pool ? { read_pool: d.read_pool } : {}),
  };
}

/**
 * The datasets to reopen and to close when the history pointer moves from
 * `from` to `to`: going back across a step that closed datasets reopens them
 * (and closes any datasets that step created); going forward reverses that.
 */
export function datasetChangesBetween(stack: Snapshot[], from: number, to: number): { reopen: SerializedDataset[]; close: SerializedDataset[] } {
  // Compute net per-dataset transition along the path so jumping across both creation and closure
  // cancels out intermediate states rather than closing and then reopening an absent dataset (L2).
  type Action = { op: 'reopen' | 'close'; ds: SerializedDataset };
  const net = new Map<string, Action>();
  const apply = (op: 'reopen' | 'close', list?: SerializedDataset[]) => {
    for (const ds of list ?? []) {
      const prev = net.get(ds.id);
      if (prev && prev.op !== op) {
        net.delete(ds.id);
      } else {
        net.set(ds.id, { op, ds });
      }
    }
  };
  if (to < from) {
    for (let i = from; i > to; i--) {
      apply('reopen', stack[i]?.closedDatasets);
      apply('close', stack[i]?.createdDatasets);
    }
  } else {
    for (let i = from + 1; i <= to; i++) {
      apply('close', stack[i]?.closedDatasets);
      apply('reopen', stack[i]?.createdDatasets);
    }
  }
  const reopen: SerializedDataset[] = [];
  const close: SerializedDataset[] = [];
  for (const item of net.values()) {
    if (item.op === 'reopen') reopen.push(item.ds);
    else close.push(item.ds);
  }
  return { reopen, close };
}

// A dataset's own-contigs reference key (services/panel_genomes.py): `contigs:<dataset id>`.
const CONTIGS_KEY = 'contigs:';
// Fields whose string values are dataset ids or per-dataset state keys.
// (`dataset_id`: a graph run's observations, ClusterMatchedRun.graph, in the server's spelling.)
const DATASET_ID_FIELDS = new Set(['datasetId', 'sourceDatasetId', 'datasetIds', 'stateKey', 'stateKeys', 'dataset_id', 'popOutOf']);
// Top-level records keyed by a dataset's state key (its id, or `<id>:…`).
const DATASET_KEYED_RECORDS = new Set([
  'selectedClusters', 'clusterAssignments', 'clusterOrder', 'clusterLabelSpace', 'readSortOrder', 'filteredReadIds',
  'readFilterSources', 'clusterFocus', 'readStateDetails', 'readScrollOffsets', 'selectedReadIds',
  'excludedReadIds', 'svSplits', 'clusterGroupLabels', 'svCarrierEvidence', 'loadAllReads',
]);
// The same, inside each cluster-tree branch (ClusterTreeNode).
const CLUSTER_TREE_NODE_KEYED_RECORDS = ['assignments', 'order', 'labelSpaces', 'focus', 'readScope', 'groupLabels', 'graphProvenance', 'graphLabelsReplaced'];

/**
 * A tree node's graph-run provenance, keyed by state key. A node saved while it held one run's provenance whole
 * (`{destinations, observations, owned}`; a development format, never released) gets that entry under each of its
 * destinations, so a pop-out still splits the node's labels by the run (Codex post-merge review, group A round 1,
 * #5). A malformed one is dropped (the pop-out then uses the current run's provenance).
 */
function keyedGraphProvenance<T>(node: T): T {
  if (!node || typeof node !== 'object' || Array.isArray(node)) return node;
  const gp = (node as { graphProvenance?: unknown }).graphProvenance;
  const { destinations, observations, owned } = (gp ?? {}) as { destinations?: unknown; observations?: unknown; owned?: unknown };
  // (A keyed entry is an object, never an array, whatever its state key.)
  if (!Array.isArray(destinations)) return node;
  const { graphProvenance: _old, ...rest } = node as Record<string, unknown>;
  if (!Array.isArray(observations) || !owned || typeof owned !== 'object' || Array.isArray(owned)) return rest as T;
  const entry = { observations, owned };
  return { ...rest, graphProvenance: Object.fromEntries(destinations.filter(k => typeof k === 'string').map(k => [k, entry])) } as T;
}

/** Every tree node with keyed graph-run provenance (the same object when none needed it). */
function withKeyedGraphProvenance(nodes: Record<string, unknown> | undefined): Record<string, unknown> {
  if (!nodes) return {};
  let changed = false;
  const out = Object.fromEntries(Object.entries(nodes).map(([id, n]) => {
    const next = keyedGraphProvenance(n);
    if (next !== n) changed = true;
    return [id, next];
  }));
  return changed ? out : nodes;
}

/**
 * Rename dataset ids in a serialized state (a reopened dataset can come back
 * under another id): the `id` of entries in `datasets`, values of the
 * dataset-id fields anywhere (panels' datasetId/stateKey, …), and the keys of
 * the per-dataset records. Nothing else: field names, labels and read names
 * that happen to equal a dataset id stay as they are. An array is taken as a
 * list of datasets (a step's closedDatasets). The renaming is simultaneous, so
 * `{a: 'b', b: 'c'}` swaps cleanly.
 */
export function remapDatasetIds<T>(value: T, idMap: Record<string, string>): T {
  if (!Object.keys(idMap).some(k => idMap[k] !== k)) return value;
  const mapId = (v: string): string => {
    if (Object.prototype.hasOwnProperty.call(idMap, v)) return idMap[v];
    const at = v.indexOf('@');
    if (at > 0) return mapId(v.slice(0, at)) + v.slice(at);
    const colon = v.indexOf(':');
    const head = colon > 0 ? v.slice(0, colon) : '';
    if (head && Object.prototype.hasOwnProperty.call(idMap, head)) return idMap[head] + v.slice(colon);
    return v;
  };
  const mapIdValues = (v: unknown): unknown =>
    typeof v === 'string' ? mapId(v) : Array.isArray(v) ? v.map(mapIdValues) : v;
  // Dataset-id fields wherever they sit (panels, cluster tree nodes, …).
  const walk = (v: unknown): unknown => {
    if (Array.isArray(v)) return v.map(walk);
    if (!v || typeof v !== 'object') return v;
    const out: Record<string, unknown> = {};
    for (const [k, x] of Object.entries(v as Record<string, unknown>)) {
      // A panel on its dataset's own contigs (reference key `contigs:<dataset id>`).
      if (k === 'genome' && typeof x === 'string' && x.startsWith(CONTIGS_KEY)) out[k] = CONTIGS_KEY + mapId(x.slice(CONTIGS_KEY.length));
      // Hub descriptors (selected hits, nested hubHit objects, graph paths and
      // association requests) keep dataset IDs in `datasets` string arrays.
      // Dataset objects and historical content identities keep their own shape.
      else if (k === 'datasets' && Array.isArray(x) && x.every(id => typeof id === 'string')) out[k] = x.map(mapId);
      else out[k] = DATASET_ID_FIELDS.has(k) ? mapIdValues(x) : walk(x);
    }
    return out;
  };
  const mapDatasets = (list: unknown): unknown => (Array.isArray(list)
    ? list.map(d => (d && typeof d === 'object' && typeof (d as { id?: unknown }).id === 'string'
      ? { ...(d as object), id: mapId((d as { id: string }).id) } : d))
    : list);
  const mapKeys = (x: unknown): unknown => (x && typeof x === 'object' && !Array.isArray(x)
    ? Object.fromEntries(Object.entries(x as Record<string, unknown>).map(([k, y]) => [mapId(k), y]))
    : x);
  const mapPrepEntry = (entry: unknown): unknown => {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return entry;
    const obj = entry as Record<string, unknown>;
    return {
      ...obj,
      ...(typeof obj.dataset_id === 'string' ? { dataset_id: mapId(obj.dataset_id) } : {}),
      ...(typeof obj.result_key === 'string' ? { result_key: mapId(obj.result_key) } : {}),
    };
  };
  const mapPrepSamples = (x: unknown): unknown => (x && typeof x === 'object' && !Array.isArray(x)
    ? Object.fromEntries(Object.entries(x as Record<string, unknown>).map(([k, y]) => [mapId(k), mapPrepEntry(y)]))
    : x);
  // A run's per-window peaks and views, keyed by each window's state key.
  const mapWindowPeaks = (x: unknown): unknown => {
    const w = walk(x) as Record<string, unknown>;
    return { ...w, byKey: mapKeys(w.byKey), ...('views' in w ? { views: mapKeys(w.views) } : {}) };
  };
  // Unmerge's steps keep the reads they moved per state key, and the other
  // clustering's order: their record keys (call on a log already walked, once).
  const mapMergeLogKeys = (w: Record<string, unknown>): Record<string, unknown> => {
    if ('otherOrder' in w) w.otherOrder = mapKeys(w.otherOrder);
    if (Array.isArray(w.steps)) {
      w.steps = w.steps.map(step => (step && typeof step === 'object' && !Array.isArray(step)
        ? { ...(step as Record<string, unknown>), moved: mapKeys((step as Record<string, unknown>).moved) }
        : step));
    }
    return w;
  };
  // A cluster-tree branch keeps its results per state key as well.
  const mapTreeNode = (node: unknown): unknown => {
    if (!node || typeof node !== 'object' || Array.isArray(node)) return node;
    const rawNode = node as Record<string, unknown>;
    // (An unkeyed provenance is keyed first, so its destinations are renamed too.)
    const out = walk(keyedGraphProvenance(node)) as Record<string, unknown>;
    for (const field of CLUSTER_TREE_NODE_KEYED_RECORDS) if (field in out) out[field] = mapKeys(out[field]);
    // Remap preparationSamples directly from rawNode so dataset_id is mapped exactly once (simultaneous swaps).
    if ('preparationSamples' in rawNode) out.preparationSamples = mapPrepSamples(rawNode.preparationSamples);
    if (out.windowPeaks && typeof out.windowPeaks === 'object') out.windowPeaks = mapWindowPeaks(out.windowPeaks);
    return out;
  };
  if (Array.isArray(value)) return mapDatasets(value) as T;
  if (!value || typeof value !== 'object') return value;
  const out: Record<string, unknown> = {};
  for (const [field, x] of Object.entries(value as Record<string, unknown>)) {
    // Saved content/provenance identities and reversible historical snapshots
    // are not the reopened dataset's locator. Keep them for deliberate relink.
    if (field === 'differencesSession') out[field] = x;
    else if (field === 'datasets') out[field] = mapDatasets(x);
    else if (field === 'clusterPreparationSamples') out[field] = mapPrepSamples(x);
    else if (DATASET_KEYED_RECORDS.has(field)) out[field] = mapKeys(x);
    else if (field === 'clusterWindowPeaks' && x && typeof x === 'object' && !Array.isArray(x)) {
      out[field] = mapWindowPeaks(x);
    } else if (field === 'clusterMatchedRun' && x && typeof x === 'object' && !Array.isArray(x)) {
      const run = walk(x) as Record<string, unknown>;
      out[field] = { ...run, assignments: mapKeys(run.assignments), panelAssignments: mapKeys(run.panelAssignments),
        windows: Array.isArray(run.windows) ? run.windows.map((w: any) => ({ ...w, key: mapId(w.key) })) : [] };
    } else if (field === 'savedClusters' && Array.isArray(x)) {
      // A saved clustering keeps its results by dataset id, and each window's peaks by state key.
      out[field] = x.map(saved => {
        if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return saved;
        const rawSaved = saved as Record<string, unknown>;
        const w = walk(saved) as Record<string, unknown>;
        for (const f of ['assignments', 'order', 'labelSpaces']) if (f in w) w[f] = mapKeys(w[f]);
        // Remap preparation metadata directly from rawSaved so simultaneous swaps never double-remap dataset_id.
        if ('preparationSamples' in rawSaved) w.preparationSamples = mapPrepSamples(rawSaved.preparationSamples);
        if (Array.isArray(w.panelResults) && Array.isArray(rawSaved.panelResults)) {
          w.panelResults = w.panelResults.map((pr, idx) => {
            const rawPr = rawSaved.panelResults && (rawSaved.panelResults as unknown[])[idx];
            if (pr && typeof pr === 'object' && !Array.isArray(pr) && rawPr && typeof rawPr === 'object' && !Array.isArray(rawPr) && 'preparationSample' in (rawPr as Record<string, unknown>)) {
              return { ...(pr as Record<string, unknown>), preparationSample: mapPrepEntry((rawPr as Record<string, unknown>).preparationSample) };
            }
            return pr;
          });
        }
        if (w.windowPeaks && typeof w.windowPeaks === 'object') w.windowPeaks = mapWindowPeaks(w.windowPeaks);
        // ...and the merges behind it (fb-n6-integ; walk renamed its stateKeys already).
        if (w.mergeLog && typeof w.mergeLog === 'object' && !Array.isArray(w.mergeLog)) w.mergeLog = mapMergeLogKeys(w.mergeLog as Record<string, unknown>);
        return w;
      });
    } else if (field === 'clusterMergeLog' && x && typeof x === 'object' && !Array.isArray(x)) {
      out[field] = mapMergeLogKeys(walk(x) as Record<string, unknown>);
    } else if (field === 'clusterTreeNodes' && x && typeof x === 'object' && !Array.isArray(x)) {
      out[field] = Object.fromEntries(Object.entries(x as Record<string, unknown>).map(([k, node]) => [k, mapTreeNode(node)]));
    } else out[field] = walk(x);
  }
  return out as T;
}

/**
 * Extend a reopen's renames so no two datasets of the history end up sharing
 * an id: when a reopened dataset takes an id another (closed) dataset of the
 * history still has, that one moves to a fresh id. (Load sample.bam twice as
 * `sample` and `sample_1`, close both, Undo twice: the second file comes back
 * as `sample`, so the first one's history id must make room.)
 */
export function collisionFreeIdMap(stack: Snapshot[], idMap: Record<string, string>): Record<string, string> {
  const historical = new Set<string>();
  for (const snap of stack) {
    for (const d of snap.state?.datasets ?? []) historical.add(d.id);
    for (const d of snap.closedDatasets ?? []) historical.add(d.id);
  }
  const out = { ...idMap };
  const taken = new Set([...historical, ...Object.values(out)]);
  for (const target of Object.values(idMap)) {
    if (!historical.has(target) || Object.prototype.hasOwnProperty.call(out, target)) continue;
    let n = 1;
    let fresh = `${target}~${n}`;
    while (taken.has(fresh)) fresh = `${target}~${++n}`;
    out[target] = fresh;
    taken.add(fresh);
  }
  return out;
}

/** A saved clusterWindowPeaks as the store takes it (null: none, or not one). */
function normalizeClusterWindowPeaks(value: unknown): ClusterWindowPeaks | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const v = value as Partial<ClusterWindowPeaks>;
  if (!Array.isArray(v.regions) || !v.byKey || typeof v.byKey !== 'object') return null;
  return { regions: v.regions, byKey: v.byKey, ...(v.scope === 'whole-view' ? { scope: v.scope } : {}),
    ...(v.views && typeof v.views === 'object' ? { views: v.views } : {}) };
}

/** Extract the restorable subset of state and convert Sets to arrays. */
/** The navigation mode a snapshot or session was saved in (older ones: linked unless a panel says otherwise). */
function savedNavigationMode(s: SerializedState): 'linked' | 'perPanel' {
  if (s.navigationMode === 'perPanel' || s.navigationMode === 'linked') return s.navigationMode;
  return (s.panels ?? []).some(p => Boolean((p as { navOwn?: boolean } | null)?.navOwn)) ? 'perPanel' : 'linked';
}

export function serializeState(state: BrowserState): SerializedState {
  // Which plugin packs wrote parts of this state: a build without one leaves them out of an undo step, a recovered
  // state or a session (api/sessionPacks.ts).
  const packs = sessionPackMarker();
  return dualWriteFrontend({
    ...(Object.keys(packs).length ? { packs } : {}),
    // Datasets (for crash recovery)
    datasets: (state.datasets || []).map(serializeDataset),
    currentGenome: (state as any).currentGenome ?? null,
    fastaPath: (state as any).fastaPath ?? null,
    ...(sequenceDigestFor((state as any).currentGenome ?? null, (state as any).fastaPath ?? null)
      ? { referenceSequenceDigest: sequenceDigestFor((state as any).currentGenome ?? null, (state as any).fastaPath ?? null) }
      : {}),
    referencePairs: (state as any).referencePairs ?? null,
    primerConfigBlastDb: state.primer?.configBlastDb ?? null,
    primerSavedPrimers: state.primer?.savedPrimers ?? [],

    // Viewport
    chrom: state.chrom,
    start: state.start,
    end: state.end,
    isReversed: state.isReversed,
    showRelativeCoords: state.showRelativeCoords,
    relativeTSS: state.relativeTSS,
    relativeGene: state.relativeGene,

    // Clustering
    selectedPeaks: serializeSet(state.selectedPeaks),
    selectedClusters: Object.fromEntries(
      Object.entries(state.selectedClusters ?? {}).map(([k, v]) => [k, serializeSet(v)]),
    ),
    peakModes: { ...state.peakModes },
    clusterK: state.clusterK,
    clusterResolution: state.clusterResolution,
    clusterMethod: state.clusterMethod,
    clusterOrderScope: state.clusterOrderScope,
    clusterPeakMode: state.clusterPeakMode,
    clusterFeatureRules: normalizeClusterFeatureRules(state.clusterFeatureRules),
    analysisSortRules: normalizeAnalysisSortRules(state.analysisSortRules),
    analysisFilterRules: normalizeAnalysisFilterRules(state.analysisFilterRules),
    // A cluster refill's labels and dynamic pan projections are live state: sessions and snapshots keep the fit's.
    clusterAssignments: fitAssignments(state.clusterAssignments, state.clusterRefillInfo, state.clusterDynamicAdded),
    svSplits: state.svSplits ?? {},
    differencesSession: state.differencesSession,
    svCarrierEvidence: state.svCarrierEvidence ?? {},
    clusterGroupLabels: state.clusterGroupLabels ?? {},
    clusterOrder: state.clusterOrder,
    clusterLabelSpace: state.clusterLabelSpace ?? {},
    clusterPatterns: state.clusterPatterns,
    clusterCentroids: state.clusterCentroids,
    clusterPeakWidths: state.clusterPeakWidths,
    clusterModelLabelSpace: state.clusterModelLabelSpace ?? null,
    clusterModelSignature: state.clusterModelSignature ?? null,
    clusterModelFitKeys: state.clusterModelFitKeys ?? null,
    clusterMetricCohort: state.clusterMetricCohort,
    clusterPeakRegions: state.clusterPeakRegions,
    clusterMatchedRun: state.clusterMatchedRun ?? null,
    clusterWindowPeaks: state.clusterWindowPeaks ?? null,
    dynamicClustering: state.dynamicClustering,
    dynamicOverlapMode: state.dynamicOverlapMode,
    clusterRefill: state.clusterRefill,
    clusterRefillMaxDistance: state.clusterRefillMaxDistance,
    clusterTreeNodes: state.clusterTreeNodes,
    clusterTreeRootIds: state.clusterTreeRootIds,
    activeClusterTreeNodeId: state.activeClusterTreeNodeId,
    readSortOrder: state.readSortOrder,
    subnucleosomalThreshold: state.subnucleosomalThreshold,
    accessibilityThreshold: state.accessibilityThreshold,
    mergeMinFraction: state.mergeMinFraction,
    mergeMaxSimilarity: state.mergeMaxSimilarity,
    mergeStrategy: state.mergeStrategy,
    mergeThresholds: { ...(state.mergeThresholds ?? {}) },
    clusterViewSettings: state.clusterViewSettings,
    clusterMergeLog: state.clusterMergeLog ?? null,

    // Filtering — convert Sets to arrays
    filteredReadIds: serializeSetRecord(
      state.filteredReadIds as Record<string, Set<string> | null>,
    ) as Record<string, string[] | null>,
    readFilterSources: state.readFilterSources,
    excludedReadIds: serializeExcludedReads(),
    pinnedReadIds: [...useReadActionsStore.getState().pinnedReadIds],
    browserPerformanceTier: getBrowserPerformanceProfile().tier,
    clusterFocus: serializeSetRecord(
      state.clusterFocus as Record<string, Set<number> | null>,
    ) as Record<string, number[] | null>,
    readStateDetails: state.readStateDetails as Record<string, Record<string, unknown>>,
    transcriptionStateFilters: normalizeTranscriptionStateFilters(state.transcriptionStateFilters),

    // Peaks/genes — peak rules and each rule's current peaks.
    peakRules: state.peakRules,
    // Always keep the peaks themselves: the saved peak selection indexes
    // into them, and auto-scan does not run while a selection exists, so a
    // restore without them showed a selection pointing at nothing.
    peaksByRule: (() => {
      const saved: Record<string, unknown[]> = {};
      for (const [ruleId, peaks] of Object.entries(state.peaksByRule)) {
        if (peaks.length > 0) saved[ruleId] = peaks.map(p => ({ ...p }));
      }
      return saved;
    })(),
    peaksLocked: state.peaksLocked,
    selectedGenes: state.selectedGenes,

    // UI settings
    viewMode: state.viewMode,
    sortMode: state.sortMode,
    sortSelection: state.sortSelection ?? null,
    filterMode: state.filterMode,
    spanningOnly: state.spanningOnly,
    downsampleCount: state.downsampleCount,
    readDisplayMode: state.readDisplayMode,
    loadAllReads: { ...(state.loadAllReads ?? {}) },
    allReadsDisplayCap: state.allReadsDisplayCap,
    backgroundReadCap: state.backgroundReadCap,
    clusterPreparationCount: state.clusterPreparationCount,
    clusterPreparationSamples: state.clusterPreparationSamples,
    analysisSampleCount: state.analysisSampleCount,
    analysisSampleSeed: state.analysisSampleSeed,
    classRegionMode: state.classRegionMode,
    enabledModTypes: normalizeLayerToggleMap(state.enabledModTypes) ?? {},
    cachedLayerTypes: normalizeLayerToggleMap(state.cachedLayerTypes) ?? {},
    legacyLayerInference: state.legacyLayerInference,
    legacyNucMinSize: state.legacyNucMinSize,
    clickTargetLayer: normalizeAnnotationLayer(state.clickTargetLayer),
    footprintAnalysisLayer: normalizeAnnotationLayer(state.footprintAnalysisLayer),
    fillSmallGaps: state.fillSmallGaps,
    fillGapSize: state.fillGapSize,
    hideTerminalGaps: state.hideTerminalGaps,
    terminalGapThreshold: state.terminalGapThreshold,
    hideShortEndFootprints: state.hideShortEndFootprints,
    minFpQuality: state.minFpQuality,
    minFootprints: state.minFootprints,
    minFootprintsAuto: state.minFootprintsAuto,
    minFootprintsAutoRelaxMin: state.minFootprintsAutoRelaxMin,
    minFootprintsAutoRelaxed: state.minFootprintsAutoRelaxed,
    minFootprintsBeforeAllReads: state.minFootprintsBeforeAllReads,
    minFootprintsRelaxed: state.minFootprintsRelaxed ? { ...state.minFootprintsRelaxed } : null,
    minFootprintsAutoRelax: state.minFootprintsAutoRelax,
    signalFilters: { ...state.signalFilters },
    showDuplicateReads: state.showDuplicateReads,
    showQcFailReads: state.showQcFailReads,
    enabledCigarTypes: { ...state.enabledCigarTypes },
    svDisplayEnabled: state.svDisplayEnabled,
    svMinLen: state.svMinLen,
    svMinSupport: state.svMinSupport,
    svMinVaf: state.svMinVaf,
    svConflictOptions: state.svConflictOptions,
    darkMode: state.darkMode,
    peakSettings: { ...state.peakSettings },
    activeColormap: migrateColormap(state.activeColormap as any),
    showHiddenTrackStrip: state.showHiddenTrackStrip,
    fillReadHeight: state.fillReadHeight,
    readSeparatorMode: state.readSeparatorMode,
    readSeparatorMinHeight: state.readSeparatorMinHeight,
    readSeparatorWidth: state.readSeparatorWidth,
    showReadTooltip: state.showReadTooltip,
    showCoverageHistogram: state.showCoverageHistogram,
    maxRegionForReads: state.maxRegionForReads,
    motifThreshold: state.motifThreshold,
    sessionName: state.sessionName,
    uiScale: state.uiScale,
    readRowHeight: state.readRowHeight,
    readScrollOffsets: { ...state.readScrollOffsets },
    showGenomeOverview: state.showGenomeOverview,
    publicMode: state.publicMode,

    // Panels
    panels: state.panels,
    fullViewPanelId: state.fullViewPanelId,
    navigationMode: state.navigationMode,
    editMode: state.editMode,
    navigatorRegions: state.navigatorRegions,
    highlights: state.highlights ?? [],

    // Selection — convert Sets to arrays
    selectedReadIds: Object.fromEntries(
      Object.entries(state.selectedReadIds).map(([k, v]) => [k, serializeSet(v)]),
    ),
    selectedDatasets: serializeSet(state.selectedDatasets),
    selectedFootprints: state.selectedFootprints,
    footprintGroups: normalizeFootprintGroups(state.footprintGroups),
    footprintCrossHighlight: state.footprintCrossHighlight,

    // Saved clusters cart
    savedClusters: state.savedClusters,
    selectedFeatures: normalizeFeatureRefs(state.selectedFeatures),
    pinnedMotifs: normalizePinnedMotifs(state.pinnedMotifs),
    motifScoreMode: state.motifScoreMode,
    motifPValue: state.motifPValue,
    customMotifs: state.customMotifs,
    // Plugin packs' state (stores/storeExtensions.ts).
    ...serializeExtensions(state),
    splitPanelReads: serializeSplitReads(state.panels),

    // Capture regions cart
    // Each region's reference is saved without the server's sequence token: a token names the file on this machine
    // (path, size, time), so a session opened elsewhere or after a re-download would refuse every export (audit 63).
    captureRegions: state.captureRegions.map(r => (r.reference?.sequence
      ? { ...r, reference: { assembly: r.reference.assembly, fasta: r.reference.fasta } } : r)),
    capturePadding: state.capturePadding,

    // Strip visibility
    hiddenStripPanels: serializeSet(state.hiddenStripPanels),

    // Row layout
    collapsedRows: serializeSet(state.collapsedRows),
    analysisStripCollapsed: state.analysisStripCollapsed,
    cooccClusterSelections: (state.cooccClusterSelections ?? []).map(entry => ({ ...entry, groupIds: [...entry.groupIds] })),

    // Track catalog + cart + saved presets (v3)
    catalog: state.catalog ?? [],
    compositeTracks: state.compositeTracks ?? [],
    savedTracks: state.savedTracks ?? [],
    coaccSettings: serializeCoaccSettings(),
    commandHistory: state.commandHistory ?? [],
  });
}

/**
 * Convert serialized state back into store-compatible partial, restoring Sets.
 *
 * @param s - The serialized snapshot state
 * @param currentState - If provided, used to validate datasets/panels (undo/redo mode).
 *   When set, datasets and panels are NOT overwritten — merge/unmerge changes backend
 *   state irreversibly. Only analysis state (clustering, sorting, filtering, UI) is restored.
 *   When null, datasets ARE restored (crash recovery mode).
 */
function deserializeState(
  s: SerializedState,
  currentState?: BrowserState,
  options: { restoreViewport?: boolean } = {},
): Partial<BrowserState> {
  // Saved by a build with plugin packs this one doesn't have: their panels (and what only they showed) left out.
  // 3.2 (hub workspace flag on): Find panels in a snapshot become the docked hub's tabs (features/hub/hubMigration.ts).
  // Whole-state migrations (3.2.1: the Insertion lens panels merge into Variants, features/variants/variantsMigration.ts).
  s = withoutMissingPackState(migrateSavedState(migrateFindIfOn(restoreHubOnly(s as unknown as Record<string, unknown>))) as unknown as SerializedState);
  const differences = restoreDifferencesSession(s as unknown as Record<string, unknown>);
  s = { ...s, ...restoreHistoricalMembership(s, differences) };
  const svSplits = normalizeSvSplits(legacySplitDefinitions(s as unknown as Record<string, unknown>));
  for (const [key, def] of Object.entries(svSplits)) {
    if (!s.differencesSession || differences.targets[key]?.frozen) def.frozenImport = true;
  }
  applyCoaccSettings(s.coaccSettings);
  applyExcludedReads(s.excludedReadIds);
  applyPinnedReads(s.pinnedReadIds);

  // Restore filteredReadIds: array → Set
  const filteredReadIds: Record<string, Set<string> | null> = {};
  for (const [k, v] of Object.entries(s.filteredReadIds ?? {})) {
    filteredReadIds[k] = v ? toSet<string>(v) : null;
  }

  // Restore clusterFocus: array → Set
  const clusterFocus: Record<string, Set<number> | null> = {};
  for (const [k, v] of Object.entries(s.clusterFocus ?? {})) {
    clusterFocus[k] = v ? toSet<number>(v) : null;
  }

  // Restore selectedReadIds: array → Set
  const selectedReadIds: Record<string, Set<string>> = {};
  for (const [k, v] of Object.entries(s.selectedReadIds ?? {})) {
    selectedReadIds[k] = toSet<string>(v);
  }

  // Determine whether to restore datasets/panels.
  // In undo/redo mode (currentState provided): only restore panels if dataset IDs match.
  // Merge/unmerge changes backend state irreversibly, so we keep current datasets/panels
  // if they've diverged.
  let datasetsAndPanels: Partial<BrowserState> = {};
  if (!currentState) {
    // Crash recovery mode — restore everything
    datasetsAndPanels = {
      ...(s.datasets ? { datasets: s.datasets as any } : {}),
      ...(s.currentGenome !== undefined ? { currentGenome: s.currentGenome } : {}),
      panels: migratePanelTracks(migrateSitePanels(migratePanelAliases((s.panels ?? []) as any[])), s.svTrackCollapsed === true) as any,
      fullViewPanelId: s.fullViewPanelId,
      navigationMode: savedNavigationMode(s),
    };
  } else {
    // Undo/redo mode — check if dataset IDs still match
    const currentDsIds = new Set(currentState.datasets.map((d: any) => d.id));
    const snapshotDsIds = new Set((s.datasets || []).map(d => d.id));
    const match = currentDsIds.size === snapshotDsIds.size &&
      [...currentDsIds].every(id => snapshotDsIds.has(id));

    if (match) {
      // Dataset IDs match — safe to restore panels (link/unlink changes, etc.)
      datasetsAndPanels = {
        panels: migratePanelTracks(migrateSitePanels(migratePanelAliases((s.panels ?? []) as any[])), s.svTrackCollapsed === true) as any,
        fullViewPanelId: s.fullViewPanelId,
        navigationMode: savedNavigationMode(s),
      };
    }
    // If IDs don't match (merge/unmerge happened), keep current datasets + panels
  }
  const performanceProfile = getBrowserPerformanceProfile();

  return validateMatchedState({
    ...datasetsAndPanels,

    // Viewport — only restore on crash recovery (no currentState).
    // For undo/redo, keep current viewport — undo should reverse the action
    // (clustering, sorting, etc.) without teleporting the user.
    ...(!currentState || options.restoreViewport ? {
      chrom: s.chrom,
      start: s.start,
      end: s.end,
      isReversed: s.isReversed,
      showRelativeCoords: s.showRelativeCoords,
      relativeTSS: s.relativeTSS,
      ...(s.relativeGene !== undefined ? { relativeGene: s.relativeGene as never } : {}),
    } : {}),
    ...(s.selectedClusters ? {
      selectedClusters: Object.fromEntries(
        Object.entries(s.selectedClusters).map(([k, v]) => [k, toSet<number>(v)]),
      ),
    } : {}),

    // Clustering
    selectedPeaks: toSet<number>(s.selectedPeaks),
    correspondenceScans: {},
    peakModes: s.peakModes as any,
    clusterK: s.clusterK,
    clusterResolution: s.clusterResolution ?? 1,
    clusterMethod: s.clusterMethod,
    clusterOrderScope: s.clusterOrderScope === 'per-panel' ? 'per-panel' : 'shared',
    clusterPeakMode: (s.clusterPeakMode ?? 'accessibility') as any,
    clusterFeatureRules: normalizeClusterFeatureRules(s.clusterFeatureRules),
    analysisSortRules: normalizeAnalysisSortRules(s.analysisSortRules),
    analysisFilterRules: normalizeAnalysisFilterRules(s.analysisFilterRules),
    clusterAssignments: s.clusterAssignments,
    clusterDynamicAdded: {},
    svSplits,
    differencesSession: differences,
    svCarrierEvidence: normalizeSvCarrierEvidence(s.svCarrierEvidence),
    clusterGroupLabels: normalizeClusterGroupLabels(s.clusterGroupLabels),
    clusterOrder: s.clusterOrder,
    // Before 3.1.4 none: every clustered panel is in the default space (one shared order).
    clusterLabelSpace: s.clusterLabelSpace && typeof s.clusterLabelSpace === 'object' ? { ...s.clusterLabelSpace } : {},
    clusterPatterns: s.clusterPatterns,
    clusterCentroids: s.clusterCentroids ?? {},
    clusterPeakWidths: s.clusterPeakWidths ?? [],
    clusterModelLabelSpace: typeof s.clusterModelLabelSpace === 'string' ? s.clusterModelLabelSpace : null,
    clusterModelSignature: typeof s.clusterModelSignature === 'string' ? s.clusterModelSignature : null,
    clusterModelFitKeys: Array.isArray(s.clusterModelFitKeys) ? s.clusterModelFitKeys.map(String) : null,
    clusterMetricCohort: s.clusterMetricCohort ?? {},
    clusterPeakRegions: s.clusterPeakRegions,
    clusterMatchedRun: s.clusterMatchedRun ?? null,
    clusterWindowPeaks: normalizeClusterWindowPeaks(s.clusterWindowPeaks),
    dynamicClustering: s.dynamicClustering,
    dynamicOverlapMode: s.dynamicOverlapMode ?? 'aggressive',
    // Older snapshots: the 3.1.4 default (on, 0.5).
    clusterRefill: s.clusterRefill ?? true,
    clusterRefillMaxDistance: clampRefillDistance(s.clusterRefillMaxDistance ?? DEFAULT_CLUSTER_REFILL_MAX_DISTANCE),
    clusterTreeNodes: withKeyedGraphProvenance(s.clusterTreeNodes) as any,
    clusterTreeRootIds: s.clusterTreeRootIds ?? [],
    activeClusterTreeNodeId: s.activeClusterTreeNodeId ?? null,
    readSortOrder: s.readSortOrder,
    subnucleosomalThreshold: s.subnucleosomalThreshold,
    accessibilityThreshold: s.accessibilityThreshold,
    ...restoredMergeSettings(s),
    clusterViewSettings: normalizeClusterViewSettings(s.clusterViewSettings),
    clusterMergeLog: normalizeMergeLog(s.clusterMergeLog),

    // Filtering
    filteredReadIds,
    readFilterSources: s.readFilterSources ?? {},
    clusterFocus,
    readStateDetails: s.readStateDetails as any,
    transcriptionStateFilters: normalizeTranscriptionStateFilters(s.transcriptionStateFilters),

    // Peaks/genes — restore peak rules + peaksByRule
    ...(s.peakRules ? { peakRules: s.peakRules as any } : {}),
    ...(s.peaksByRule ? { peaksByRule: s.peaksByRule as any } : (
      // Legacy migration: convert old customPeaks to peaksByRule
      s.customPeaks && (s.customPeaks as any[]).length > 0
        ? { peaksByRule: { 'default-custom': s.customPeaks } as any }
        : {}
    )),
    peaksLocked: s.peaksLocked ?? false,
    selectedGenes: s.selectedGenes as any,

    // UI settings
    viewMode: s.viewMode as any,
    sortMode: s.sortMode as any,
    sortSelection: typeof s.sortSelection === 'string' ? s.sortSelection : null,
    filterMode: s.filterMode as any,
    spanningOnly: s.spanningOnly,
    downsampleCount: s.downsampleCount,
    readDisplayMode: s.readDisplayMode === 'all' ? 'all' : 'sample',
    loadAllReads: s.loadAllReads && typeof s.loadAllReads === 'object' ? { ...s.loadAllReads } : {},
    allReadsDisplayCap: s.allReadsDisplayCap ?? performanceProfile.defaultAllReadsDisplayCap,
    backgroundReadCap: Object.prototype.hasOwnProperty.call(s, 'backgroundReadCap')
      ? (s.backgroundReadCap ?? null)
      : performanceProfile.defaultBackgroundReadCap,
    clusterPreparationCount: s.clusterPreparationCount ?? null,
    clusterPreparationSamples: s.clusterPreparationSamples ?? {},
    analysisSampleCount: s.analysisSampleCount ?? null,
    analysisSampleSeed: s.analysisSampleSeed ?? 'fiberbrowser-analysis',
    classRegionMode: isClassRegionMode(s.classRegionMode) ? s.classRegionMode : DEFAULT_CLASS_REGION_MODE,
    enabledModTypes: (normalizeLayerToggleMap(s.enabledModTypes as any) ?? {}) as any,
    cachedLayerTypes: normalizeLayerToggleMap(s.cachedLayerTypes as any) ?? {},
    legacyLayerInference: s.legacyLayerInference ?? true,
    legacyNucMinSize: s.legacyNucMinSize ?? 90,
    clickTargetLayer: normalizeAnnotationLayer(s.clickTargetLayer),
    footprintAnalysisLayer: normalizeAnnotationLayer(s.footprintAnalysisLayer),
    fillSmallGaps: s.fillSmallGaps,
    fillGapSize: s.fillGapSize,
    hideTerminalGaps: s.hideTerminalGaps,
    terminalGapThreshold: s.terminalGapThreshold,
    hideShortEndFootprints: s.hideShortEndFootprints ?? true,
    minFpQuality: s.minFpQuality,
    minFootprints: s.minFootprints,
    // A restored value is the user's unless the save says it was the untouched default.
    minFootprintsAuto: s.minFootprintsAuto ?? false,
    minFootprintsAutoRelaxMin: typeof s.minFootprintsAutoRelaxMin === 'number' && s.minFootprintsAutoRelaxMin >= 0 ? s.minFootprintsAutoRelaxMin : 10,
    minFootprintsBeforeAllReads: s.minFootprintsBeforeAllReads ?? (s.minFootprints >= 0 ? s.minFootprints : DEFAULT_MIN_FOOTPRINTS),
    // "Min footprints is off" is about the live setting: gone once a restore turns it back on.
    ...(s.minFootprints !== 0 ? { minFootprintsNotice: null } : {}),
    minFootprintsRelaxed: normalizeMinFootprintsRelaxed(s.minFootprintsRelaxed),
    minFootprintsAutoRelax: s.minFootprintsAutoRelax !== false,
    // Who set 0: the save says; an older save without the field restores as the user's own value (Codex r3 M13: the
    // live view's automatic origin must not carry over into a restored explicit 0).
    minFootprintsAutoRelaxed: typeof s.minFootprintsAutoRelaxed === 'boolean' ? s.minFootprints === 0 && s.minFootprintsAutoRelaxed : false,
    signalFilters: normalizeSignalFilters(s.signalFilters),
    showDuplicateReads: s.showDuplicateReads ?? false,
    showQcFailReads: s.showQcFailReads ?? false,
    enabledCigarTypes: s.enabledCigarTypes,
    svDisplayEnabled: s.svDisplayEnabled ?? true,
    svMinLen: clampMinSvLen(s.svMinLen ?? SV_MIN_LEN_DEFAULT),
    svConflictOptions: normalizeSvConflictOptions(s.svConflictOptions),
    svMinSupport: clampMinSvSupport(s.svMinSupport ?? SV_MIN_SUPPORT_DEFAULT),
    svMinVaf: clampMinSvVaf(s.svMinVaf ?? SV_MIN_VAF_DEFAULT),
    // Theme and UI size are preferences, not steps: undo/redo keep the current ones.
    ...(!currentState && s.darkMode !== undefined ? { darkMode: s.darkMode } : {}),
    peakSettings: s.peakSettings,
    activeColormap: migrateColormap(s.activeColormap as any),
    showHiddenTrackStrip: s.showHiddenTrackStrip ?? true,
    fillReadHeight: s.fillReadHeight,
    readSeparatorMode: s.readSeparatorMode === 'fixed' || s.readSeparatorMode === 'off' ? s.readSeparatorMode : 'auto',
    readSeparatorMinHeight: typeof s.readSeparatorMinHeight === 'number' ? s.readSeparatorMinHeight : 3,
    readSeparatorWidth: typeof s.readSeparatorWidth === 'number' ? s.readSeparatorWidth : 1,
    showReadTooltip: s.showReadTooltip,
    showCoverageHistogram: s.showCoverageHistogram,
    maxRegionForReads: s.maxRegionForReads ?? performanceProfile.defaultMaxRegionForReads,
    motifThreshold: s.motifThreshold,
    sessionName: s.sessionName,
    ...(!currentState && s.uiScale !== undefined ? { uiScale: s.uiScale } : {}),
    readRowHeight: s.readRowHeight,
    readScrollOffsets: s.readDisplayMode === 'all' ? s.readScrollOffsets ?? {} : {},
    showGenomeOverview: s.showGenomeOverview ?? true,
    publicMode: s.publicMode ?? false,

    editMode: s.editMode,
    navigatorRegions: (s.navigatorRegions ?? []) as any,
    highlights: normalizeHighlights(s.highlights),

    // Selection
    selectedReadIds,
    selectedDatasets: toSet<string>(s.selectedDatasets),
    selectedFootprints: s.selectedFootprints as any,
    footprintGroups: normalizeFootprintGroups(s.footprintGroups),
    footprintCrossHighlight: s.footprintCrossHighlight,

    // Saved clusters cart
    savedClusters: (s.savedClusters ?? []) as any,
    selectedFeatures: normalizeFeatureRefs(s.selectedFeatures),
    ...(s.pinnedMotifs ? { pinnedMotifs: normalizePinnedMotifs(s.pinnedMotifs) } : {}),
    // a snapshot from before the toggle: relative mode (the scoring it was made with)
    motifScoreMode: s.motifScoreMode == null ? 'relative' : normalizeScoreMode(s.motifScoreMode),
    ...(s.motifPValue != null ? { motifPValue: clampMotifP(s.motifPValue) } : {}),
    ...(s.customMotifs ? { customMotifs: normalizeCustomMotifs(s.customMotifs) } : {}),
    // Plugin packs' state (stores/storeExtensions.ts).
    ...(restoreExtensions(s as unknown as Record<string, unknown>) as Partial<BrowserState>),

    // Capture regions cart
    // Regions keep the reference they were made on (the saved one; audit 63 e8).
    captureRegions: stampReference((s.captureRegions ?? []) as CaptureRegion[],
      { assembly: s.currentGenome ?? null, fasta: s.fastaPath ?? null }) as any,
    capturePadding: s.capturePadding ?? 0,

    // Strip visibility
    ...(s.hiddenStripPanels ? { hiddenStripPanels: new Set([...toSet<string>(s.hiddenStripPanels)].map(t => canonicalPanelType(t))) } : {}),

    // Row layout
    ...(s.collapsedRows ? { collapsedRows: toSet<number>(s.collapsedRows) } : {}),
    ...(s.analysisStripCollapsed !== undefined ? { analysisStripCollapsed: s.analysisStripCollapsed } : {}),
    ...(s.cooccClusterSelections ? { cooccClusterSelections: s.cooccClusterSelections.map(entry => ({ ...entry, groupIds: [...entry.groupIds] })) } : {}),

    // Track catalog + cart (v3 schema). When the snapshot was written before
    // P3 (no `catalog`/`compositeTracks` keys), leave the current store
    // values alone — legacy ortho-${n} slots still render through the
    // SubTrackDispatch fallback path until the user explicitly creates a
    // composite or the backend migration runs.
    ...(s.catalog ? { catalog: stripCatalogTrackIndices(s.catalog) } : {}),
    ...(s.compositeTracks ? { compositeTracks: s.compositeTracks } : {}),
    ...(s.savedTracks ? { savedTracks: s.savedTracks } : {}),
    commandHistory: s.commandHistory ?? currentState?.commandHistory ?? [],

    // Primer config — restore BLAST DB and saved primers. Merge with the
    // current primer state so transient fields (mode, dafcQuads,
    // cartTrackDisplay, ...) aren't clobbered with undefined, which would
    // crash the panel on render.
    ...(s.primerConfigBlastDb !== undefined || s.primerSavedPrimers !== undefined
      ? {
          primer: {
            ...(currentState?.primer ?? {}),
            targetStart: null,
            targetEnd: null,
            pair: null,
            configFasta: currentState?.primer?.configFasta ?? null,
            configBlastDb: s.primerConfigBlastDb ?? null,
            designing: false,
            error: null,
            designResults: [],
            savedPrimers: (s.primerSavedPrimers as any[]) ?? [],
            dafcQuads: [],
            mode: currentState?.primer?.mode ?? 'standard',
            cartTrackDisplay: currentState?.primer?.cartTrackDisplay ?? 'off',
          },
        }
      : {}),
  } as Partial<BrowserState>);
}

/**
 * A saved state as the store takes it back whole (crash recovery, reopening
 * the last session): every field undo knows, so a field added to snapshots
 * comes back there too.
 */
export function deserializeSavedState(s: SerializedState): Partial<BrowserState> {
  return deserializeState(s);
}

/** Structural equality of restored state values (plain data, Sets and Maps): an undo step leaves the values it does
 * not change exactly as they are, so nothing subscribed to them re-runs. */
export function sameRestoredValue(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) return false;
  if (a instanceof Set || b instanceof Set) {
    if (!(a instanceof Set && b instanceof Set) || a.size !== b.size) return false;
    for (const v of a) if (!b.has(v)) return false;
    return true;
  }
  if (a instanceof Map || b instanceof Map) {
    if (!(a instanceof Map && b instanceof Map) || a.size !== b.size) return false;
    for (const [k, v] of a) if (!b.has(k) || !sameRestoredValue(v, b.get(k))) return false;
    return true;
  }
  if (Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) {
    const bb = b as unknown[];
    return a.length === bb.length && a.every((v, i) => sameRestoredValue(v, bb[i]));
  }
  const ka = Object.keys(a as object), kb = Object.keys(b as object);
  if (ka.length !== kb.length) return false;
  return ka.every(k => Object.prototype.hasOwnProperty.call(b, k)
    && sameRestoredValue((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]));
}

/**
 * What an undo/redo/jump applies: only the restored fields that differ from the current state (the others keep their
 * references, so their effects and fetches do not re-run), and whether the read lanes must repaint
 * (`refreshGeneration`): only when a field the snapshot carries changed, and not when only refresh-free fields did (a
 * saved geometry's star). Fields the restore derives on its own (not in the snapshot) are applied when they differ,
 * never a reason to repaint by themselves; their own subscribers react. Audit: undoing a star replayed
 * a whole session restore (genome check, tracks, read reloads, nucleosome requests).
 *
 * `current`: the current state put through the same serialize/restore: a carried field the restore only normalises
 * (defaults filled in, aliases mapped) or resets (Fit scroll offsets) is applied but never a reason to repaint.
 * `carried`: the snapshot's own keys.
 */
export function restoreDelta(restored: Partial<BrowserState>, state: BrowserState,
  free: ReadonlySet<string> = refreshFreeKeys(), current?: Partial<BrowserState>,
  carried?: ReadonlySet<string>): { patch: Partial<BrowserState>; refresh: boolean } {
  const patch: Record<string, unknown> = {};
  let refresh = false;
  const base = (current ?? {}) as Record<string, unknown>;
  const live = state as unknown as Record<string, unknown>;
  for (const [key, value] of Object.entries(restored)) {
    if (sameRestoredValue(value, live[key])) continue;
    patch[key] = value;
    const isCarried = !carried || carried.has(key);
    if (isCarried && !free.has(key) && !(key in base && sameRestoredValue(value, base[key]))) refresh = true;
  }
  return { patch: patch as Partial<BrowserState>, refresh };
}

// ============================================================
// HISTORY SLICE — Implementation
// ============================================================

export function createHistorySlice(
  set: (partial: Partial<BrowserState> | ((state: BrowserState) => Partial<BrowserState>)) => void,
  get: () => BrowserState,
): HistorySlice {
  // Reopen or close the datasets that the steps crossed closed (async: files
  // are opened by the server). Jobs run one after another, in the order the
  // pointer moved, so Undo then Redo before the reopen finishes still ends
  // with the dataset closed; history stays paused until the last one is done.
  let reconcileQueue: Promise<void> = Promise.resolve();
  let reconcileInFlight = 0;
  const reconcileDatasets = (from: number, to: number) => {
    const preview = datasetChangesBetween(get()._historyStack, from, to);
    if (preview.reopen.length === 0 && preview.close.length === 0) return;
    reconcileInFlight += 1;
    // Say so at once ("Reopening …"); the work itself waits on the server.
    set((s) => ({
      reopeningDatasets: [...(s.reopeningDatasets ?? []), ...preview.reopen.map(d => d.label)],
      _historyPaused: true,
    }) as Partial<BrowserState>);
    reconcileQueue = reconcileQueue
      .then(() => import('../utils/datasetUndo'))
      // Read the step again when the job starts: an earlier job may have
      // renamed the ids of datasets it reopened.
      .then(m => m.reconcileClosedDatasets(datasetChangesBetween(get()._historyStack, from, to)))
      .catch(() => undefined)
      .finally(() => {
        reconcileInFlight -= 1;
        if (reconcileInFlight > 0) return;
        // The datasets now match the current step: bring back its panels and
        // layout too (with any reopened dataset's new id), then resume history.
        try { get().reapplyCurrentSnapshot(); } finally {
          set({ reopeningDatasets: [], _historyPaused: false, _lastRestoreTime: Date.now() } as Partial<BrowserState>);
        }
      });
  };

  /** An undo/redo/jump's delta (restoreDelta) against the current state as the same restore would give it back. */
  const deltaFor = (snapshotState: SerializedState, state: BrowserState, restoreViewport: boolean) => {
    const restored = deserializeState(snapshotState, state, { restoreViewport });
    let current: Partial<BrowserState> | undefined;
    try { current = deserializeState(serializeState(state), state, { restoreViewport }); } catch { current = undefined; }
    return restoreDelta(restored, state, refreshFreeKeys(), current, new Set(Object.keys(snapshotState ?? {})));
  };

  const restoreSnapshotAt = (index: number, restoreViewport = false) => {
    const state = get();
    if (index < 0 || index >= state._historyStack.length) return;

    const snapshot = state._historyStack[index];
    if (!snapshot) return;
    const from = state._historyPointer;

    const { patch, refresh } = deltaFor(snapshot.state, state, restoreViewport);
    set({
      ...patch,
      _historyPointer: index,
      _lastRestoreTime: Date.now(),
      ...(refresh ? { refreshGeneration: state.refreshGeneration + 1 } : {}),
    } as Partial<BrowserState>);

    reconcileDatasets(from, index);
  };

  return {
    _historyStack: [],
    _historyPointer: -1,
    _maxHistorySize: 30,
    _historyPaused: false,
    _lastRestoreTime: 0,
    commandHistory: [],
    reopeningDatasets: [],

    remapHistoryDatasetIds: (reopened) => {
      if (!Object.keys(reopened).some(k => reopened[k] !== k)) return {};
      const idMap = collisionFreeIdMap(get()._historyStack, reopened);
      set((s) => {
        return {
        _historyStack: s._historyStack.map(snap => ({
          ...snap,
          state: remapDatasetIds(snap.state, idMap),
          ...(snap.closedDatasets ? { closedDatasets: remapDatasetIds(snap.closedDatasets, idMap) } : {}),
          ...(snap.createdDatasets ? { createdDatasets: remapDatasetIds(snap.createdDatasets, idMap) } : {}),
        })),
        } as Partial<BrowserState>;
      });
      return idMap;
    },

    reapplyCurrentSnapshot: () => {
      const state = get();
      const snapshot = state._historyStack[state._historyPointer];
      if (!snapshot) return;
      const restored = deserializeState(snapshot.state, state, { restoreViewport: true });
      set({ ...restored, _lastRestoreTime: Date.now(), refreshGeneration: state.refreshGeneration + 1 } as Partial<BrowserState>);
    },

    foldIntoCurrentSnapshot: (snapshotState) => {
      if (get()._historyPaused) return;
      set((s) => {
        const current = s._historyStack[s._historyPointer];
        if (!current) return {};
        const stack = s._historyStack.slice();
        stack[s._historyPointer] = { ...current, state: snapshotState };
        return { _historyStack: stack };
      });
    },

    rewriteSnapshots: (ids, update) => {
      if (get()._historyPaused || !ids.length) return;
      const wanted = new Set(ids);
      set((s) => {
        if (!s._historyStack.some(x => x.id != null && wanted.has(x.id))) return {};
        return { _historyStack: s._historyStack.map(x => (x.id != null && wanted.has(x.id) ? { ...x, state: update(x.state) } : x)) };
      });
    },

    pushSnapshot: (label: string, options) => {
      const state = get();
      const kind = options?.kind ?? inferSnapshotKind(label);
      const serialized = serializeState(state);
      if (echoesRestore(state, serialized, kind, options?.explicit)) return;

      const coalesceKey = coalesceKeyFor(kind, options?.coalesceKey);
      const snapshot: Snapshot = {
        label,
        timestamp: Date.now(),
        state: serialized,
        kind,
        coalesceKey,
        id: ++snapshotSeq,
        ...(isBaselineKey(options?.coalesceKey) ? { baseline: true } : {}),
        ...(options?.closedDatasets?.length ? { closedDatasets: options.closedDatasets } : {}),
        ...(options?.createdDatasets?.length ? { createdDatasets: options.createdDatasets } : {}),
      };

      set((s) => {
        // Truncate any forward history (we branched)
        const stack = s._historyStack.slice(0, s._historyPointer + 1);
        const last = stack[stack.length - 1];
        const coalesceMs = options?.coalesceMs ?? 4000;
        if (
          coalesceKey &&
          last?.coalesceKey === coalesceKey &&
          snapshot.timestamp - last.timestamp <= coalesceMs &&
          // Never into a step Undo/Redo just went back to: that step stays.
          last.timestamp >= s._lastRestoreTime
        ) {
          stack[stack.length - 1] = snapshot;
        } else {
          stack.push(snapshot);
        }

        // Enforce max size — drop oldest
        trimHistory(stack, s._maxHistorySize);

        return {
          _historyStack: stack,
          _historyPointer: stack.length - 1,
        };
      });
    },

    pushSerializedSnapshot: (label: string, snapshotState, options) => {
      const state = get();
      const kind = options?.kind ?? inferSnapshotKind(label);
      if (echoesRestore(state, snapshotState, kind)) return;

      const coalesceKey = coalesceKeyFor(kind, options?.coalesceKey);
      const snapshot: Snapshot = {
        label,
        timestamp: Date.now(),
        state: snapshotState,
        kind,
        coalesceKey,
        id: ++snapshotSeq,
        ...(isBaselineKey(options?.coalesceKey) ? { baseline: true } : {}),
      };

      set((s) => {
        const stack = s._historyStack.slice(0, s._historyPointer + 1);
        const last = stack[stack.length - 1];
        const coalesceMs = options?.coalesceMs ?? 4000;
        if (
          coalesceKey &&
          last?.coalesceKey === coalesceKey &&
          snapshot.timestamp - last.timestamp <= coalesceMs &&
          last.timestamp >= s._lastRestoreTime
        ) {
          stack[stack.length - 1] = snapshot;
        } else {
          stack.push(snapshot);
        }

        trimHistory(stack, s._maxHistorySize);

        return {
          _historyStack: stack,
          _historyPointer: stack.length - 1,
        };
      });
    },

    undo: () => {
      const state = get();
      if (state._historyPointer <= 0) return; // Nothing to undo

      const targetIdx = state._historyPointer - 1;
      const snapshot = state._historyStack[targetIdx];
      if (!snapshot) return;
      const from = state._historyPointer;

      // Pass current state so deserialize can validate datasets/panels. Bump
      // refreshGeneration so read/track fetch hooks repaint from restored
      // filters, cart state, viewport, and cluster state immediately.
      const { patch, refresh } = deltaFor(snapshot.state, state, true);
      set({
        ...patch,
        _historyPointer: targetIdx,
        _lastRestoreTime: Date.now(),
        ...(refresh ? { refreshGeneration: state.refreshGeneration + 1 } : {}),
      } as Partial<BrowserState>);

      reconcileDatasets(from, targetIdx);
    },

    redo: () => {
      const state = get();
      if (state._historyPointer >= state._historyStack.length - 1) return;

      const targetIdx = state._historyPointer + 1;
      const snapshot = state._historyStack[targetIdx];
      if (!snapshot) return;
      const from = state._historyPointer;

      const { patch, refresh } = deltaFor(snapshot.state, state, true);
      set({
        ...patch,
        _historyPointer: targetIdx,
        _lastRestoreTime: Date.now(),
        ...(refresh ? { refreshGeneration: state.refreshGeneration + 1 } : {}),
      } as Partial<BrowserState>);

      reconcileDatasets(from, targetIdx);
    },

    canUndo: () => {
      const state = get();
      return state._historyPointer > 0;
    },

    canRedo: () => {
      const state = get();
      return state._historyPointer < state._historyStack.length - 1;
    },

    getHistoryLabels: () => {
      const state = get();
      return state._historyStack.map((snap, i) => ({
        label: snap.label,
        timestamp: snap.timestamp,
        isCurrent: i === state._historyPointer,
        kind: snap.kind ?? inferSnapshotKind(snap.label),
      }));
    },

    restoreSnapshot: (index, options) => {
      restoreSnapshotAt(index, options?.restoreViewport ?? false);
    },

    jumpToSnapshot: (index: number) => {
      restoreSnapshotAt(index, false);
    },

    clearHistory: () => {
      set({
        _historyStack: [],
        _historyPointer: -1,
      });
    },

    addCommandHistoryEntry: (entry) => set(state => ({
      commandHistory: [entry, ...(state.commandHistory ?? [])].slice(0, 100),
    })),

    updateCommandHistoryEntry: (id, updates) => set(state => ({
      commandHistory: (state.commandHistory ?? []).map(entry =>
        entry.id === id ? { ...entry, ...updates } : entry
      ),
    })),

    clearCommandHistory: () => set({ commandHistory: [] }),
  };
}
