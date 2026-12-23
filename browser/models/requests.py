"""Pydantic request models extracted from server.py.

All request/response models used by API endpoints. Organized by feature area.
"""

import math
from typing import Annotated, Any, Optional, List, Dict, Literal, Union
from pydantic import BaseModel, BeforeValidator, Field, model_validator


class PerformanceModeRequest(BaseModel):
    mode: Literal['auto', 'low', 'standard', 'high', 'custom'] = 'auto'
    browser_tier: Optional[Literal['low', 'standard', 'high']] = None
    custom: Optional[Dict[str, Any]] = None
    persist: bool = True


def _reject_removed_transcription_state(value: Any) -> Any:
    # The legacy "hyperburst" Pol II state was removed; old sessions/API
    # callers may still send it, so give a clear 422 instead of a bare
    # Literal mismatch.
    if isinstance(value, str) and value.strip().lower() == "hyperburst":
        raise ValueError(
            "The 'hyperburst' transcription state has been removed; "
            "use 'pause', 'pic' or 'elongating'"
        )
    return value


def _check_merge_strategy(value: Any) -> Any:
    # "Merge by" (services/cluster_analysis.MERGE_STRATEGIES): a plain 422 for an unknown one.
    allowed = ("cosine", "correlation", "difference", "js", "connectivity")
    if value is None:
        return "cosine"
    if isinstance(value, str) and value.strip().lower() in allowed:
        return value.strip().lower()
    raise ValueError(f"Unknown merge strategy {value!r}: use one of {', '.join(allowed)}")


MergeStrategy = Annotated[str, BeforeValidator(_check_merge_strategy)]


TranscriptionStateKind = Annotated[
    Literal["pause", "pic", "elongating"],
    BeforeValidator(_reject_removed_transcription_state),
]


# ── Dataset Management ──────────────────────────────────────────────────────

class AddDatasetRequest(BaseModel):
    path: Optional[str] = None
    paths: Optional[List[str]] = None
    label: Optional[str] = None
    url: Optional[str] = None
    # A live-lift dataset's linked source view opens its BAM as a native dataset: that dataset's id. The page shows
    # such a dataset only in its source view (a reload without a session opens no panel of its own for it).
    lift_source_of: Optional[str] = None

class MergeDatasetsRequest(BaseModel):
    dataset_ids: List[str]
    label: Optional[str] = None

class UnmergeDatasetsRequest(BaseModel):
    dataset_id: str

class DatasetChemistryRequest(BaseModel):
    persist: bool = False
    platform: Optional[Literal["pacbio", "nanopore", "illumina"]] = None
    chemistry: Literal['ddda', 'dddb', 'hia5-pacbio', 'hia5-nanopore']


class PopOutOrigin(BaseModel):
    chrom: str
    start: int
    end: int


class PopOutSourceSpec(BaseModel):
    source_dataset_id: str
    source_panel_id: Optional[str] = None
    source_label: Optional[str] = None
    cluster_ids: List[int]
    combine: Literal["union", "separate"] = "union"
    mode: Literal["follow", "freeze", "snapshot"] = "follow"
    membership: Literal["current", "fit"] = "current"
    include_unassigned: bool = False
    origin: Optional[PopOutOrigin] = None
    assignments: Optional[Dict[str, int]] = None
    fit_assignments: Optional[Dict[str, int]] = None
    read_ids: Optional[List[str]] = None
    exclude_read_ids: Optional[List[str]] = None
    strand: Optional[Literal["CT", "GA"]] = None
    fit_id: Optional[str] = None
    label_space: Optional[str] = None
    fit_model: Optional[Dict[str, Any]] = None
    cluster_labels: Optional[Dict[str, str]] = None
    meta_locus_name: Optional[str] = None
    twin_pair_key: Optional[str] = None
    labels: Optional[List[str]] = None
    colors: Optional[List[str]] = None
    # When True (and membership == "current"), resolve full working-set refill on the server
    # (reusing cached refill assignments when available) instead of requiring a giant assignments dict over HTTP.
    resolve_refill: bool = False
    # Preview-only fits (displayed_reads_v1) are rejected unless explicitly opted into.
    allow_preview: bool = False


class PopOutClustersRequest(BaseModel):
    sources: List[PopOutSourceSpec]
    max_created: int = 8
    max_members: int = 500_000


class RefreshReadPoolRequest(BaseModel):
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    added_members: Optional[List[str]] = None
    read_ids: Optional[List[str]] = None
    exclude_read_ids: Optional[List[str]] = None
    strand: Optional[Literal["CT", "GA"]] = None
    source_fit_id: Optional[str] = None
    reconnect: bool = False


class RestoreReadPoolRequest(BaseModel):
    id: Optional[str] = None
    label: Optional[str] = None
    color: Optional[str] = None
    read_pool: Dict[str, Any]
    read_pool_payload: Dict[str, Any]
    verify_fingerprints: bool = True


# ── Peak Scanning & Clustering ──────────────────────────────────────────────

def _whole_base(value: Any, rounding, field: str) -> Any:
    # A footprint class's edges are medians of call edges and can fall on a
    # half base (47515967.5). Peak regions are whole bases: a fractional edge
    # is widened outward (floor start, ceil end) so the region covers the class.
    if isinstance(value, bool):
        raise ValueError(f"peak region {field} must be a genomic position (whole bases), not {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"peak region {field} must be a finite genomic position, not {value!r}")
        return int(rounding(value))
    return value


class PeakRegion(BaseModel):
    start: Annotated[int, BeforeValidator(lambda v: _whole_base(v, math.floor, 'start'))]
    end: Annotated[int, BeforeValidator(lambda v: _whole_base(v, math.ceil, 'end'))]
    mode: str = 'accessibility'  # 'accessibility', 'tf', 'modification', 'annotation', or 'off'

class ScanPeaksRequest(BaseModel):
    # One-release compatibility controls (the owner accepted local Rare as default).
    execution_engine: Literal['scan', 'legacy'] = 'scan'
    tier_rule: Literal['local', 'window'] = 'local'
    lift_hap: Optional[str] = None
    strand: Optional[Literal["CT", "GA"]] = None
    min_width: int = 80
    min_reads: int = 5
    smooth_width: int = 100
    threshold_strong: float = 0.50
    threshold_medium: float = 0.30
    threshold_weak: float = 0.15
    threshold_rare: float = 0.08
    # Widest call kept as a peak (bp); wider ones are the view's background
    # accessibility and come back under "broad_peaks". 0 = no limit.
    max_peak_width: int = Field(2000, ge=0)
    save_plot: bool = False
    downsample: Optional[int] = None
    read_ids: Optional[List[str]] = None
    read_ids_by_dataset: Optional[Dict[str, List[str]]] = None
    dataset_ids: Optional[List[str]] = None
    exact_read_ids: bool = False
    filter_groups: Optional[List[List[str]]] = None
    union_scopes: Optional[List[Dict[str, Any]]] = None
    sample_seed: Optional[str] = None
    signal_source: str = 'accessibility'
    return_signal: bool = False
    signal_bins: int = 500

class ClusterRequest(BaseModel):
    peak_indices: List[int]
    k: int = 5
    filter_mode: str = "either"

class ClusterViewport(BaseModel):
    dataset_id: str
    result_key: str
    chrom: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    read_ids: Optional[List[str]] = None
    # Reads hidden in this panel (Hide read): left out of this window (a dynamic reassignment; Codex round 3 #5).
    exclude_read_ids: Optional[List[str]] = None
    lift_hap: Optional[str] = None
    strand: Optional[Literal["CT", "GA"]] = None  # DAF-seq panel showing one strand
    # This window's own peaks (absolute), matched one-to-one and equal in width
    # to every other window's, so reads at different loci cluster together.
    peak_regions: Optional[List[PeakRegion]] = None
    # True on displayed-only / preview windows so read_ids match exact analysis_id / id
    # without numeric-suffix aliasing admitting undisplayed molecules.
    exact_read_ids: bool = False
    # Immutable fitted read identities for focused refill preservation under working-set caps.
    fitted_read_ids: Optional[List[str]] = None
    # Conjunctive mixed-namespace filter groups (e.g. qualified alignment-record + QNAME restrictions)
    # evaluated against complete row identity keys before sampling/refill caps (Round 26 M3).
    filter_groups: Optional[List[List[str]]] = None
    # Disjunction of panel predicates for shared observations (Round 35 H3).
    union_scopes: Optional[List[Dict[str, Any]]] = None


class ClusterReference(BaseModel):
    """An earlier fit whose numbers this fit takes (per-panel clustering matched to a shared reference): each new
    cluster takes the number of the reference centroid nearest it (one-to-one, least total distance); a cluster without
    a counterpart takes next_id, next_id + 1, ... The caller sends one only for a fit on the reference's features."""
    label_space: str
    centroids: Dict[int, List[float]]
    next_id: int = 0


class ClusterAllRequest(BaseModel):
    # The fit's label space (cluster_fit_id of the datasets it numbers): the browser's, so a render shares one cluster
    # order across exactly the datasets the browser does. None: a new id.
    label_space: Optional[str] = None
    # Match this fit's numbers to an earlier fit (ClusterReference); the response says so (matched_label_space).
    reference: Optional[ClusterReference] = None
    # A target in distinct BAM read names, selected before tag decoding.
    # None preserves the full-cohort API behavior.
    preparation_sample_count: Optional[int] = Field(None, ge=1, le=100000)
    viewports: Optional[List[ClusterViewport]] = None
    peak_regions: List[PeakRegion] = []
    peak_indices: List[int] = []
    k: int = 5
    method: str = 'combinatorial'
    dataset_ids: List[str] = []
    read_ids: Optional[Dict[str, List[str]]] = None
    # Reads the user hid in each panel (Hide read): never clustered.
    exclude_read_ids: Optional[Dict[str, List[str]]] = None
    # The same for each viewport (by its result key): one panel's hidden reads stay in another panel of its dataset.
    exclude_read_ids_by_view: Optional[Dict[str, List[str]]] = None
    max_reads: Optional[int] = None
    sample_seed: Optional[str] = None
    extra_chroms: Optional[List[str]] = None
    subnucleosomal_threshold: int = 90
    accessibility_threshold: float = 0.5
    cluster_feature_rules: List[Dict[str, Any]] = []
    # method="graph": communities of the t-SNE neighbourhood graph; higher
    # resolution gives more, smaller clusters.
    resolution: float = Field(1.0, gt=0, le=20)
    # True for display-only preview passes while full refinement is pending.
    is_preview: bool = False
    # False: compute and stage fit without mutating server dataset state until caller
    # validates the response and commits via commit_staged_fit(s).
    publish: bool = True
    # Optional logical run ID grouping multi-round staged fits so LRU eviction expires whole runs, never an active round.
    staged_run_id: Optional[str] = None
    # Commit one or more previously staged publish=False fits atomically under the mutation lock after token validation.
    commit_staged_fit: Optional[str] = None
    commit_staged_fits: Optional[List[str]] = None
    # Optional preview-refinement cluster permutation applied atomically inside commit_staged_fits so
    # server stored assignments and centroids match client relabeling (Round 36 H2).
    commit_label_map: Optional[Dict[int, int]] = None
    # Non-mutating lookup of whether staged handles were already committed and remain current on the workspace.
    check_staged_commit_receipts: Optional[List[str]] = None
    # Conditionally roll back a committed staged fit if it is still the active revision on every affected dataset.
    rollback_staged_fits: Optional[List[str]] = None
    # Finalize an accepted committed staged fit, detaching its rollback snapshot and obsolete predecessor chain.
    finalize_staged_fits: Optional[List[str]] = None

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_null_lifecycle_fields(cls, data: Any) -> Any:
        # Explicit null for staged lifecycle fields must never silently fall through to
        # ordinary clustering / _publish_empty_fit (Round 34 H1 / Round 37 H2).
        if isinstance(data, dict):
            for field_name in (
                "staged_run_id",
                "commit_staged_fit",
                "commit_staged_fits",
                "commit_label_map",
                "check_staged_commit_receipts",
                "rollback_staged_fits",
                "finalize_staged_fits",
            ):
                if field_name in data and data[field_name] is None:
                    raise ValueError(f"Lifecycle field '{field_name}' cannot be null")
            if "staged_run_id" in data:
                if data.get("publish", True) is not False:
                    raise ValueError("staged_run_id requires publish=False")
                other_lifecycle = any(
                    k in data
                    for k in (
                        "commit_staged_fit",
                        "commit_staged_fits",
                        "commit_label_map",
                        "check_staged_commit_receipts",
                        "rollback_staged_fits",
                        "finalize_staged_fits",
                    )
                )
                if other_lifecycle:
                    raise ValueError("staged_run_id cannot be combined with staged lifecycle actions")
            if "commit_label_map" in data:
                has_commit_target = bool(data.get("commit_staged_fit")) or (
                    isinstance(data.get("commit_staged_fits"), list) and len(data["commit_staged_fits"]) > 0
                )
                if not has_commit_target:
                    raise ValueError("commit_label_map requires commit_staged_fit or non-empty commit_staged_fits")
                other_lifecycle = any(
                    k in data
                    for k in ("check_staged_commit_receipts", "rollback_staged_fits", "finalize_staged_fits")
                )
                if other_lifecycle:
                    raise ValueError("commit_label_map cannot be combined with non-commit lifecycle actions")
        return data

class MatchedViewPanel(BaseModel):
    """One dataset panel of a comparison view; its results come back under result_key."""
    dataset_id: str
    result_key: str
    read_ids: Optional[List[str]] = None
    exact_read_ids: bool = False
    filter_groups: Optional[List[List[str]]] = None
    union_scopes: Optional[List[Dict[str, Any]]] = None
    # Reads hidden in the panel (Hide read): never clustered.
    exclude_read_ids: Optional[List[str]] = None
    lift_hap: Optional[str] = None
    strand: Optional[Literal["CT", "GA"]] = None


class MatchedClusterView(BaseModel):
    """One side of a two-view comparison: a locus, its panels and its matched features."""
    id: str
    chrom: str
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    panels: List[MatchedViewPanel]
    # Absolute features in genomic order; feature i of each view is matched.
    peak_regions: List[PeakRegion]
    # The view runs the other way (an inverted haplotype or locus): its features
    # are matched right to left and each is read in reverse.
    reverse: bool = False


class MatchedClusterRequest(BaseModel):
    views: List[MatchedClusterView]
    # joint: one model over both views (shared, comparable states).
    # separate: one model per view (each view's own states).
    mode: Literal["joint", "separate"] = "joint"
    # separate mode: True (default) renumbers each later view's states to the first view's state with the nearest
    # centroid on the matched features (one to one; unmatched states get new numbers), so a number, colour and
    # place mean the closest state in both views; False numbers each view's states apart (label_space per_view).
    match_labels: bool = True
    k: int = Field(default=5, ge=1, le=200)
    method: str = "kmeans"
    bins_per_feature: int = Field(default=20, ge=2, le=200)
    balance_views: bool = True
    max_reads: Optional[int] = None
    sample_seed: Optional[str] = None
    subnucleosomal_threshold: int = 90
    accessibility_threshold: float = 0.5


class DissolveClusterRequest(BaseModel):
    lift_hap_by_dataset: Optional[Dict[str, str]] = None
    cluster_to_dissolve: int
    current_assignments: Dict[str, Dict[str, int]]
    peak_regions: List[PeakRegion] = []
    dataset_ids: List[str] = []
    subnucleosomal_threshold: int = 90
    accessibility_threshold: float = 0.5
    sample_seed: Optional[str] = None
    cluster_feature_rules: List[Dict[str, Any]] = []
    # The fit's molecule metric cohort (as on AssignToClustersRequest): metric columns rank these reads against the
    # fitted reads. Absent: the stored clustering's (no explicit peaks), else the reads of this request.
    cluster_metric_cohort: Optional[Dict[str, Any]] = None

class AutoCullRequest(BaseModel):
    lift_hap_by_dataset: Optional[Dict[str, str]] = None
    current_assignments: Dict[str, Dict[str, int]]
    peak_regions: List[PeakRegion] = []
    dataset_ids: List[str] = []
    subnucleosomal_threshold: int = 90
    accessibility_threshold: float = 0.5
    min_fraction: float = 0.05
    max_cosine_similarity: float = 0.95
    # "Merge by": how two clusters are judged alike (None threshold: the
    # strategy's default; for cosine, max_cosine_similarity as before).
    merge_strategy: MergeStrategy = 'cosine'
    merge_threshold: Optional[float] = None
    # Benjamini–Hochberg q cutoff of the "difference" strategy's per-position tests.
    merge_alpha: float = Field(0.01, gt=0, lt=1)
    sample_seed: Optional[str] = None
    cluster_feature_rules: List[Dict[str, Any]] = []
    # The fit's molecule metric cohort (as on AssignToClustersRequest): metric columns rank these reads against the
    # fitted reads. Absent: the stored clustering's (no explicit peaks), else the reads of this request.
    cluster_metric_cohort: Optional[Dict[str, Any]] = None

class AssignToClustersRequest(BaseModel):
    viewports: Optional[List[ClusterViewport]] = None
    lift_hap_by_dataset: Optional[Dict[str, str]] = None
    peak_regions: List[PeakRegion] = []
    # Combinatorial dynamic reassignment uses binary patterns. Non-combinatorial
    # methods (kmeans, etc.) supply per-cluster centroids + the feature-column
    # widths instead, and reassign reads to the nearest centroid.
    cluster_patterns: Dict[int, List[int]] = {}
    cluster_centroids: Optional[Dict[int, List[float]]] = None
    cluster_peak_widths: Optional[List[int]] = None
    # The fit's molecule metric cohort ({metric: {values, counts}}, as cluster_all returns it with the patterns or
    # centroids): metric columns rank the view's reads against the fitted reads. Absent: against the view's own.
    cluster_metric_cohort: Optional[Dict[str, Any]] = None
    overlap_mode: str = 'aggressive'  # 'aggressive' (assign if overlaps any peak) | 'conservative' (require all peaks)
    dataset_ids: List[str] = []
    read_ids: Optional[Dict[str, List[str]]] = None
    exclude_read_ids: Optional[Dict[str, List[str]]] = None
    exclude_read_ids_by_view: Optional[Dict[str, List[str]]] = None
    subnucleosomal_threshold: int = 90
    accessibility_threshold: float = 0.5
    sample_seed: Optional[str] = None
    cluster_feature_rules: List[Dict[str, Any]] = []
    # The model's fit (the browser's label space): its labels are merged only into a dataset that fit numbered
    # (cluster_fit_id; Codex round 3 #5). Absent: the dataset's own (older clients).
    label_space: Optional[str] = None
    # Cluster refill: a read farther than this from every cluster (mean squared difference over its observed features,
    # 0-1; services/dynamic_clustering.DEFAULT_REFILL_MAX_DISTANCE) stays Unassigned. None: no cutoff (dynamic
    # reassignment as before).
    max_distance: Optional[float] = None
    # False: a result only, the workspace's stored assignments left as they are (the notebook's cluster refill: its fit
    # may not be the stored one; final 3.1.4 audit #7).
    publish: bool = True
    # True when the panel is explicitly showing all reads (All display mode or direct CIGAR/SV),
    # so dynamic pan reassignment matches the full display cohort instead of hash-sampling.
    full_working_set: bool = False
    # Per-dataset full-working-set overrides (e.g. "Load all" enabled on only one dataset).
    full_working_set_datasets: Optional[List[str]] = None
    # Pinned read IDs active in the display so dynamic pan reassignment keeps pinned reads in scope.
    pin_ids: Optional[List[str]] = None
    # Accepted dynamic pan assignments published after frontend focus/refill checks pass.
    publish_assignments: Optional[Dict[str, Dict[str, int]]] = None
    # Per-dataset (dataset_generation:cluster_fit_revision:cluster_fit_id) tokens returned
    # with publish=False computation and validated under the state lock on publication.
    publish_tokens: Optional[Dict[str, str]] = None

class ClusterExpandRequest(BaseModel):
    cluster_ids: List[int] = []
    max_reads: int = 500
    dataset_id: Optional[str] = None
    sample_seed: Optional[str] = None
    # Optional frontend assignment override (active cluster-tree branch). When
    # provided, takes precedence over the backend's stored dataset assignments.
    cluster_assignments: Optional[Dict[str, Dict[str, int]]] = None

class ClusterVPlotRequest(BaseModel):
    size_bin: int = 10
    pos_bin: int = 10
    size_min: int = 10
    size_max: int = 300
    log_norm: bool = True
    smooth: float = 1.0
    layer: Optional[str] = None
    normalize: str = "per_cluster"
    # "midpoint": the traditional V-plot (each footprint counted at its centre);
    # "span": "full footprint", each footprint adds to every position it covers.
    mode: str = "midpoint"
    # Each size row over its mean across the window: enrichment of footprints
    # of that size at a position over the window's expectation for that size.
    row_normalize: bool = False
    # With row_normalize: size rows drawn from fewer footprints than this are
    # left blank (a handful of footprints is all noise once divided by its mean).
    row_min_footprints: int = 20
    sample_seed: Optional[str] = None
    cluster_assignments: Optional[Dict[str, Dict[str, int]]] = None
    # Footprint size enrichment (fb size-enrichment). All optional: a request
    # without them is answered exactly as before.
    # "cluster": one matrix per cluster (needs assignments); "all": one matrix
    # per dataset from every read in its working set (no clustering needed),
    # under the cluster key -1; "pooled": every named dataset's reads summed
    # into one matrix (raw sums, finished once), under data["__pooled__"][-1].
    group_by: str = "cluster"
    # Restrict to these datasets (None: the analysis scope's datasets).
    dataset_ids: Optional[List[str]] = None
    # "row" | "column" | "oe" | "raw"; None: row_normalize decides (row / raw).
    normalization: Optional[str] = None
    # Separable Gaussian, one sigma per axis in bp (0 = off on that axis).
    # Both None: the older `smooth` (one sigma in bins on both axes).
    sigma_size_bp: Optional[float] = Field(None, ge=0, le=10_000)
    sigma_pos_bp: Optional[float] = Field(None, ge=0, le=100_000)
    # True: the matrix holds the values themselves (enrichment ratios or
    # counts, no log1p, not scaled to a maximum; blank cells null) with the
    # reads and footprints behind each matrix. False: the older scaled matrix.
    raw_values: bool = False
    # Plots summaries: the box mean's seeded Poisson bootstrap over reads (size_from, size_to, pos_from, pos_to
    # genomic, resamples, seed); each raw group answers box_ci {lo, hi, units} (services/box_bootstrap).
    box_bootstrap: Optional[Dict[str, Any]] = None
    # Plots' read sampling: a random N reads per dataset by the stable rule (services/stable_sample: smallest
    # blake2b keys of (seed, dataset, read name)); None: every read.
    sample_n: Optional[int] = Field(None, ge=1, le=10_000_000)
    sample_seed_int: int = 1

class ProjectionRequest(BaseModel):
    lift_hap_by_dataset: Optional[Dict[str, str]] = None
    dataset_ids: List[str] = []
    peak_regions: List[PeakRegion] = []
    # t-SNE by default: it keeps each read's nearest neighbours together.
    method: str = 'tsne'
    # t-SNE embeds at most this many reads (a seeded subsample); the rest are
    # placed by their nearest embedded reads. None: the default cap.
    max_reads: Optional[int] = Field(None, ge=4)
    # Per-read DAF strand (CT/GA) for the export: loads the reads' deamination
    # marks, which takes seconds on large windows, so only when asked.
    include_strands: bool = False
    n_components: int = 2
    subnucleosomal_threshold: int = 90
    accessibility_threshold: float = 0.5
    simulate_autocull: bool = False
    min_fraction: float = 0.05
    max_cosine_similarity: float = 0.95
    # "Merge by": how two clusters are judged alike (None threshold: the
    # strategy's default; for cosine, max_cosine_similarity as before).
    merge_strategy: MergeStrategy = 'cosine'
    merge_threshold: Optional[float] = None
    # Benjamini–Hochberg q cutoff of the "difference" strategy's per-position tests.
    merge_alpha: float = Field(0.01, gt=0, lt=1)
    sample_seed: Optional[str] = None
    cluster_feature_rules: List[Dict[str, Any]] = []
    # The fit's molecule metric cohort (as on AssignToClustersRequest): metric columns rank these reads against the
    # fitted reads. Absent: the stored clustering's (no explicit peaks), else the reads of this request.
    cluster_metric_cohort: Optional[Dict[str, Any]] = None
    cluster_assignments: Optional[Dict[str, Dict[str, int]]] = None
    # The reads the map is laid out from (dataset -> read ids; a panel whose hidden clusters were filled from all
    # reads: the fit's members). Every other read of cluster_assignments is placed on that map by its nearest laid-out
    # reads (as reads over max_reads are). None: all of them (3.1.4).
    map_read_ids: Optional[Dict[str, List[str]]] = None
    # Build the map from another cluster mode (a layer, or a nuc.* mode) at the same peaks: every peak's mode becomes
    # this one. None: the modes the clustering used (the default; the merge preview then matches Merge).
    feature_mode: Optional[str] = None


class ClusterMoleculesRequest(BaseModel):
    """Per-molecule summaries for the cluster map's colours (m6A per kb, span, layer shares, layer at a position)."""
    lift_hap_by_dataset: Optional[Dict[str, str]] = None
    dataset_ids: List[str] = []
    cluster_assignments: Optional[Dict[str, Dict[str, int]]] = None
    sample_seed: Optional[str] = None
    # A reference position: each molecule's layer there ('state'). None: summaries only.
    position: Optional[int] = None


# ── Filtering & Sorting ────────────────────────────────────────────────────

class FilterRequest(BaseModel):
    """Filter reads by accessibility peaks."""
    peak_regions: List[PeakRegion] = []
    peak_indices: List[int] = []
    filter_mode: str = "either"
    layer: Optional[str] = None
    sample_seed: Optional[str] = None
    # Live lift: a split panel's haplotype (dataset id -> MAT/PAT or a map haplotype key); absent: every haplotype.
    lift_hap_by_dataset: Optional[Dict[str, str]] = None

class ProjectionSortSettings(BaseModel):
    peak_regions: List[PeakRegion] = []
    cluster_feature_rules: List[Dict[str, Any]] = []
    subnucleosomal_threshold: int = 90
    max_reads: Optional[int] = Field(None, ge=4)
    # The whole clustering the Projection tab maps (dataset -> read -> cluster).
    # The request's cluster_assignments / read_ids may be a subset (selected or
    # focused clusters, a filter): only those reads are ordered, but along the
    # map of all of them, so the order matches the map on screen.
    cluster_assignments: Optional[Dict[str, Dict[str, int]]] = None
    # The fit's molecule metric cohort, as the Projection tab sends it (ProjectionRequest.cluster_metric_cohort).
    cluster_metric_cohort: Optional[Dict[str, Any]] = None
    # The reads the map is laid out from (ProjectionRequest.map_read_ids): under cluster refill, the fit's members;
    # the refilled reads are placed on it. None: every read of cluster_assignments (3.1.4).
    map_read_ids: Optional[Dict[str, List[str]]] = None


class SortReadsRequest(BaseModel):
    dataset_ids: List[str] = []
    sort_by: str = 'rule'
    rule: Optional[dict] = None
    descending: bool = True
    linked: bool = True
    read_ids: Optional[Dict[str, List[str]]] = None
    # Reads the user hid in each panel (Hide read), by dataset: never sorted, nor counted in a cluster's value.
    exclude_read_ids: Optional[Dict[str, List[str]]] = None
    cluster_assignments: Optional[Dict[str, Dict[str, int]]] = None
    peak_regions: Optional[List[List[int]]] = None
    selected_peak_windows: Optional[List[List[int]]] = None
    layer: Optional[str] = None
    transcription_state: Optional[TranscriptionStateKind] = None
    gene_ids: List[str] = []
    sample_seed: Optional[str] = None
    # sort_by="projection": the features of the Projection tab's map (its
    # peaks, cluster rules and threshold); None uses the stored clustering's.
    projection: Optional[ProjectionSortSettings] = None
    # Live lift: a split panel's haplotype (dataset id -> MAT/PAT or a map haplotype key); absent: every haplotype.
    lift_hap_by_dataset: Optional[Dict[str, str]] = None
    # sort_by="value": a per-molecule scalar ('nuc.nrl', 'nfr.openness': services/nuc/scalars.py); missing values
    # sort last.
    molecule_metric: Optional[str] = None
    # sort_by="feature_hub": the number of these hub hits where the read's state is `state`.
    feature_hub: Optional[Dict[str, Any]] = None


class AnalysisFilterRequest(BaseModel):
    dataset_ids: List[str] = []
    metric: Literal["count", "occupancy", "rate", "accessibility", "value"] = "count"
    operator: Literal["gt", "gte", "lt", "lte", "eq", "between"] = "gte"
    threshold: float = 1
    # operator "between": threshold <= value <= threshold_max.
    threshold_max: Optional[float] = None
    # metric "value": a per-molecule scalar (services/nuc/scalars.py); a missing value never passes.
    molecule_metric: Optional[str] = None
    # metric "count" of hub hits: {hits: [{set_id, hit_id, chrom, start, end}], state: '1' | '0'}.
    feature_hub: Optional[Dict[str, Any]] = None
    rule: Optional[dict] = None
    peak_regions: Optional[List[List[int]]] = None
    scope_windows: Optional[List[List[int]]] = None
    layer: Optional[str] = None
    transcription_state: Optional[TranscriptionStateKind] = None
    gene_ids: List[str] = []
    sample_seed: Optional[str] = None
    # Live lift: a split panel's haplotype (dataset id -> MAT/PAT or a map haplotype key); absent: every haplotype.
    lift_hap_by_dataset: Optional[Dict[str, str]] = None

class TranscriptionStateFilterRequest(BaseModel):
    """Filter reads by transcription state criteria."""
    dataset_ids: List[str] = []
    gene_ids: List[str]
    filters: dict
    sample_seed: Optional[str] = None

class Pol2COMRequest(BaseModel):
    dataset_ids: List[str] = []
    gene_ids: List[str] = []
    fp_size_min: int = 35
    fp_size_max: int = 65
    n_bins: int = 100
    smoothing_sigma: float = 2.0
    sample_seed: Optional[str] = None

class AutozoomRequest(BaseModel):
    distance: int = 1000
    dataset_ids: List[str] = []
    min_reads: int = 5
    primer_clip: int = 50
    cluster_window: int = Field(100, gt=0)  # bin width in bp; 0 would divide by zero

class ReadStatsRegion(BaseModel):
    """Reads selected in a panel at another locus, looked up there."""
    chrom: str
    start: int
    end: int
    read_ids_by_dataset: Dict[str, List[str]]


class ReadStatsRequest(BaseModel):
    # The read track's read policy and footprint-quality gate: QC-fail and duplicate reads are hidden unless
    # their toggles show them, and footprints below min_fp_quality (legacy nq) are dropped, as the read track
    # does. The colour-rule quality filters are the server's (state.quality_filters).
    # A field left out is the request's read filters (its query, the browser's: Codex r2 H1, a client policy sent
    # only in the query was ignored for the body's defaults).
    include_qcfail: Optional[bool] = None
    include_duplicates: Optional[bool] = None
    min_fp_quality: Optional[int] = None
    # Min footprints as the read track applies it: hide_uncalled=false (or
    # min_footprints=-1) is its "All reads, including uncalled" choice; which reads it
    # hid in the region, by reason, is part of the summary.
    hide_uncalled: Optional[bool] = None
    min_footprints: Optional[int] = None
    read_ids_by_dataset: Dict[str, List[str]]
    sample_seed: Optional[str] = None
    # Live lift: a split panel's haplotype (dataset id -> MAT/PAT or a map haplotype key); absent: every haplotype.
    lift_hap_by_dataset: Optional[Dict[str, str]] = None
    extra_regions: List[ReadStatsRegion] = []

class LiveFigureState(BaseModel):
    """What an open browser tab currently shows (pushed by the frontend)."""
    viewport: Dict[str, Any]
    frontend_state: Dict[str, Any]
    layout: Optional[Dict[str, int]] = None
    workspace_generation: Optional[int] = None
    window_id: Optional[str] = None
    panel_read_scopes: Optional[Dict[str, Any]] = None


class FigureRequest(BaseModel):
    """Render a figure exactly as the browser's Export button would.

    ``source="current"`` uses the view last shown in the open browser tab;
    ``session``/``session_path`` use a saved session instead. Region fields
    override the source's viewport.
    """
    source: Literal["current", "session"] = "current"
    session: Optional[Dict[str, Any]] = None
    session_path: Optional[str] = None
    # Load the session's datasets into this server first when some are not
    # loaded. This replaces what the open browser tab shows.
    load_session: bool = False
    region: Optional[str] = None
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    format: Literal["png", "svg", "pdf"] = "png"
    # Output pixels per CSS pixel for PNG (like the Export panel's 1x-4x).
    scale: float = 2.0
    # Track-area size in CSS pixels; defaults to the browser tab's size.
    width: Optional[int] = None
    height: Optional[int] = None
    include_title: bool = False
    title: Optional[str] = None
    include_coords: bool = False
    expand_read_tracks: bool = True
    match_read_counts: bool = False
    # Text, labels, row heights and strokes at the session's UI size (False: 100%).
    match_ui_size: bool = True
    show_nudges: bool = False
    timeout_ms: Optional[int] = None


class RenderRequest(BaseModel):
    # Optional for the headless engine with a session or the open tab.
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    dataset_id: Optional[str] = None
    tracks: List[str] = ["axis", "meta", "peaks", "reads", "genes"]
    width: int = 2000
    row_height: int = 3
    max_reads: int = 500
    title: Optional[str] = None
    use_clusters: bool = False
    # Kept True for existing scripts; the browser (and /api/render/figure)
    # defaults to all overlapping reads.
    spanning_only: bool = True
    read_ids: Optional[List[str]] = None
    sort_by: Optional[str] = None
    n_clusters: int = 3
    cluster_order: Optional[Dict[str, List[int]]] = None
    # Datasets without an explicit cluster_order: "shared" (default) draws every dataset's clusters in one shared
    # similarity order; "per_panel" orders each dataset on its own (the pre-3.1.4 behaviour).
    cluster_order_scope: Literal["shared", "per_panel"] = "shared"
    read_sort_order: Optional[Dict[str, List[str]]] = None
    show_mods: bool = False
    show_deam_opportunities: bool = False
    show_fire: bool = False
    show_cigar: bool = False
    show_layers: bool = False
    tf_overlay: Optional[Dict[str, Any]] = None
    show_labels: bool = True
    colors: Optional[Dict[str, str]] = None
    quality_shading: bool = False
    format: str = "png"
    dpi: int = 150
    subnuc_threshold: int = 90
    dataset_ids: Optional[List[str]] = None
    sample_seed: Optional[str] = None
    # Headless engine, scripted figures (services/figure/options.py; a session's "headless_figure" block can set
    # these too). None / unset: the view's own behaviour, unchanged.
    max_reads_by_dataset: Optional[Dict[str, int]] = None   # reads per panel, by dataset id, panel id or label
    hide_tracks: Optional[List[str]] = None                 # rows to leave out: "sv", "coverage", "axis", ...
    annotations: Optional[Dict[str, Any]] = None            # BED overlay, opening classes, side stats
    page_size: Optional[Any] = None                         # "180x120mm", "7x5in", [w, h, "mm"]
    page_fit: Optional[Literal["contain", "width", "height", "stretch"]] = None
    min_font_pt: Optional[float] = None                     # smallest text on the page, in final points
    raster_dpi: Optional[float] = None                      # read rasters (and PNG) at this many px per inch
    pdf_fonts: Optional[Literal["standard", "truetype"]] = None  # "truetype": embedded TrueType (fonttype 42)
    # The metaprofiles' x-axis for this figure: {mode, anchor, gene, position, ruler, ruler_height} over the view's own
    # (a relative axis band under each metaprofile; services/figure/tracks/relative_axis.py).
    metaprofile_axis: Optional[Dict[str, Any]] = None
    manifest: bool = False                  # JSON reply: the figure (base64) plus per-panel read counts and stats
    manifest_read_ids: bool = False         # the manifest also lists each panel's drawn read ids, in order
    # A meta-locus (pooled loci, services/figure/meta_locus.py): {bed, anchor, flank_bp, datasets, seed, count, ...}
    # or a pool id. A session saved on a meta:<pool> view brings its own; this one wins.
    meta_locus: Optional[Union[Dict[str, Any], str]] = None
    # "numpy" = original PIL/numpy compositor with hard-coded 3-bin palette.
    # "playwright" = drive the live React app via headless Chromium so colors,
    # rules, layers, and cluster state match the on-screen browser exactly.
    # "headless" (default) = the browser's view drawn in Python (services/figure):
    #   same panels, tracks, labeling, clusters; no browser needed.
    # "numpy" = the original PIL compositor (legacy).
    # "playwright" = drive the live React app via headless Chromium.
    engine: Literal["headless", "numpy", "playwright"] = "headless"
    # Headless engine: where the view comes from. "auto" = session if given,
    # else the open browser tab if any, else the browser's defaults.
    source: Literal["auto", "session", "current", "defaults"] = "auto"
    session: Optional[Dict[str, Any]] = None
    session_path: Optional[str] = None
    load_session: bool = False  # headless: load the session's datasets when missing here
    region: Optional[str] = None  # headless: "chr1:1,000-2,000" instead of chrom/start/end
    scale: float = 2.0  # PNG output pixels per page pixel
    include_coords: bool = False  # headless: region coordinates under the figure
    # When True, render-mode CSS leaves the in-track overlay nudges visible
    # (read-filter-empty / span-empty / hints / aggressive-filter banner).
    # Default False keeps figure renders clean. Only meaningful when
    # engine="playwright".
    show_nudges: bool = False
    # Per-request Playwright render timeout in ms. Accept the frontend/JS-style
    # key used by the headless worker contract.
    timeout_ms: Optional[int] = Field(default=None, alias="timeoutMs")

class RenderClusterRequest(BaseModel):
    """/api/render/cluster: re-cluster a session's panels reproducibly (services/figure/recluster.py)."""
    session: Optional[Dict[str, Any]] = None
    session_path: Optional[str] = None
    load_session: bool = True
    region: Optional[str] = None
    method: str = "kmeans"
    k: int = Field(5, ge=1, le=200)
    seed: str = "fiberbrowser-analysis"
    features: Optional[List[List[int]]] = None   # absolute [start, end) intervals; None: the whole region
    feature_mode: str = "accessibility"
    balance_windows: bool = True
    max_reads: Optional[int] = Field(None, ge=1)
    dataset_ids: Optional[List[str]] = None
    subnucleosomal_threshold: int = 90
    accessibility_threshold: float = 0.5
    # A meta-locus view (services/figure/meta_locus.py): the spec or pool id; a session on a meta:<pool> view brings its
    # own. features_relative: [from, to] bp from the anchor; default on a meta-locus: +-anchor_window around it.
    meta_locus: Optional[Union[Dict[str, Any], str]] = None
    features_relative: Optional[List[List[int]]] = None
    anchor_window: int = Field(500, ge=1, le=50_000)
    # A panel's saved read filter: "auto" applies it unless none of its reads is in the data (a swap), "apply"
    # always, "ignore" never. Hidden reads (Hide read) are always left out (audit 63 B-H10).
    saved_read_filters: Literal["auto", "apply", "ignore"] = "auto"


class CompileRegion(BaseModel):
    chrom: str
    start: int
    end: int
    label: Optional[str] = None

class CompileRequest(BaseModel):
    regions: List[CompileRegion]
    dataset_ids: Optional[List[str]] = None
    # None: the request's Spanning reads only (the read track's; Codex r2 H1)
    spanning: Optional[bool] = None
    max_reads_per_region: int = 200
    anchor: str = 'center'
    target_width: Optional[int] = None
    sample_seed: Optional[str] = None
    include_deam_opportunities: bool = False


# ── Session Management ──────────────────────────────────────────────────────

class SessionExportRequest(BaseModel):
    """Frontend sends viewport and UI state for session export."""
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    frontend_state: Optional[dict] = None
    include_checkpoints: bool = False

class SessionImportRequest(BaseModel):
    """Import a session from JSON."""
    session: dict
    # Relinked file locations (saved path -> path on this computer).
    path_mapping: Optional[dict] = None
    # For v3.0 sessions carrying a project's checkpoints, import them into a new local project.
    import_checkpoints: bool = True
    # Optional safety-backup protection token guarding an automatic safety backup across session replace (R10-H05).
    protection_token: Optional[str] = None
    # Server-enforced atomic check for automatic launch/IndexedDB reopen (R14-H09).
    require_empty_workspace: bool = False
    # Require explicit caller acceptance before activating a legacy session whose frozen consensus runs failed (R14-M03).
    allow_incomplete_consensus: bool = False
    # Enforce exact Phase 2/3 eligibility checks (refuse meta-locus, untrusted registry caches, etc.) on crash recovery (R15-H07, R15-H09).
    strict_exact_eligibility: bool = False
    # Explicitly require verified sequence_digest or trusted .source metadata on registry-only reference recovery (R15-H07).
    strict_reference_identity: bool = False


class SessionFileCheckRequest(BaseModel):
    """Check a session's input files, optionally relinking missing ones."""
    session: dict
    # Optional: the frontend sends explicit nulls.
    mapping: Optional[dict] = None
    anchor: Optional[dict] = None       # {"old": saved path, "new": located path}
    search_root: Optional[str] = None   # folder to search for the remaining files


# ── Primer Design ───────────────────────────────────────────────────────────

class PrimerDesignRequest(BaseModel):
    chrom: str
    start: int
    end: int
    min_product: int = 5000
    max_product: int = 50000
    min_tm: float = 55
    max_tm: float = 65
    max_tm_diff: float = 2.0
    min_len: int = 18
    max_len: int = 25
    max_g_count: int = 2
    max_run_length: int = 4
    max_gc_pct: float = 70.0
    tm_method: str = "primer3"
    check_tandem_repeats: bool = True
    check_three_prime_specificity: bool = True
    # Primers on a loaded plasmid map: whether the template is in the BLAST database ('auto': a contig of
    # the database's FASTA is, a plasmid map is not, so every database hit counts as off-target), and
    # whether they are also checked against the plasmid itself for a single binding site.
    template_in_db: Literal['auto', 'yes', 'no'] = 'auto'
    check_template_self: bool = True
    optimize_for: str = "closest"
    max_results: int = 5
    min_spacing: int = 50
    exclude_regions: Optional[List[List[int]]] = None

class DafcPrimerDesignRequest(BaseModel):
    chrom: str
    x_start: int
    x_end: int
    y_start: int
    y_end: int
    y_chrom: Optional[str] = None
    min_product: int = 5000
    max_product: int = 50000
    min_tm: float = 55
    max_tm: float = 65
    max_tm_diff: float = 2.0
    min_len: int = 18
    max_len: int = 25
    max_g_count: int = 2
    max_run_length: int = 4
    max_gc_pct: float = 70.0
    tm_method: str = "primer3"
    check_tandem_repeats: bool = True
    check_three_prime_specificity: bool = True
    # Primers on a loaded plasmid map: whether the template is in the BLAST database ('auto': a contig of
    # the database's FASTA is, a plasmid map is not, so every database hit counts as off-target), and
    # whether they are also checked against the plasmid itself for a single binding site.
    template_in_db: Literal['auto', 'yes', 'no'] = 'auto'
    check_template_self: bool = True
    optimize_for: str = "closest"
    max_results: int = 5
    min_spacing: int = 50
    exclude_regions: Optional[Dict[str, List[List[int]]]] = None
    sample_seed: Optional[str] = None

class FourCPrimerDesignRequest(BaseModel):
    chrom: str
    start: int
    end: int
    min_spacing: int = 50
    max_spacing: int = 500
    min_tm: float = 55
    max_tm: float = 65
    max_tm_diff: float = 2.0
    min_len: int = 18
    max_len: int = 25
    max_g_count: int = 2
    max_run_length: int = 4
    max_gc_pct: float = 70.0
    tm_method: str = "primer3"
    check_tandem_repeats: bool = True
    check_three_prime_specificity: bool = True
    # Primers on a loaded plasmid map: whether the template is in the BLAST database ('auto': a contig of
    # the database's FASTA is, a plasmid map is not, so every database hit counts as off-target), and
    # whether they are also checked against the plasmid itself for a single binding site.
    template_in_db: Literal['auto', 'yes', 'no'] = 'auto'
    check_template_self: bool = True
    max_results: int = 5
    exclude_regions: Optional[List[List[int]]] = None


# ── Jupyter Integration ─────────────────────────────────────────────────────

class GotoRequest(BaseModel):
    chrom: str
    start: int
    end: int

class BrowserActionsRequest(BaseModel):
    """Queue UI-equivalent browser actions for the active frontend to execute."""
    actions: List[Dict[str, Any]]
    label: str = "Jupyter"

class ReadOrderRequest(BaseModel):
    read_ids: List[str]
    dataset_id: Optional[str] = None

class HighlightRequest(BaseModel):
    type: str = "read"
    read_ids: Optional[List[str]] = None
    footprints: Optional[List[dict]] = None
    color: str = "#ff0000"
    label: Optional[str] = None
    dataset_id: Optional[str] = None

class PushReadsRequest(BaseModel):
    reads: List[dict]
    label: str = "Jupyter"

class GotoGeneRequest(BaseModel):
    gene: str
    padding: int = 2000

class PushReadsReplaceRequest(BaseModel):
    reads: List[dict]
    label: str = "Jupyter"

class JupyterFilterRequest(BaseModel):
    """Filter by read IDs (Jupyter). Renamed from duplicate FilterRequest."""
    read_ids: List[str]
    dataset_id: Optional[str] = None

class MarkerRequest(BaseModel):
    markers: List[dict]
    group: str = "default"

class FootprintColorRequest(BaseModel):
    footprint_colors: Dict[str, List[dict]]
    group: str = "default"


# ── Footprint Analysis ──────────────────────────────────────────────────────

class FootprintAnalysisRequest(BaseModel):
    footprints: List[Dict]
    dataset_ids: List[str]
    # DAF-seq panels showing one strand: dataset id -> 'CT' / 'GA'.
    strand_by_dataset: Optional[Dict[str, Literal["CT", "GA"]]] = None
    auto_motifs: bool = True
    custom_motif_names: Optional[List[str]] = None
    motif_track_indices: Optional[List[int]] = None
    custom_pwms: Optional[List[Dict[str, Any]]] = None
    motif_threshold: float = 0.8
    # Motif scoring (services/motif_scoring.py): 'p' (default; per-matrix p-value) or 'relative' (motif_threshold, the
    # older share of each matrix's score range). Omitted with motif_threshold set: relative (older clients).
    motif_mode: Optional[Literal["p", "relative"]] = None
    motif_p: float = 1e-4
    motif_background: Literal["genome", "uniform"] = "genome"
    # Report the species' default key factors (motif_scoring.PINNED_DEFAULTS) when custom_motif_names is not given.
    pinned_defaults: bool = False
    flank_bp: int = 20
    profile_window: int = 500
    groups: Optional[List[Dict]] = None
    read_ids_by_dataset: Optional[Dict[str, List[str]]] = None
    read_scopes_by_dataset: Optional[Dict[str, Dict[str, Any]]] = None
    max_reads: Optional[int] = None
    sample_seed: Optional[str] = None
    include_read_analysis: bool = True
    include_sequences: bool = True
    include_motifs: bool = True
    include_overlap: bool = True
    include_overlap_sizes: bool = True
    include_profiles: bool = True
    include_vplot: bool = True
    include_coocc: bool = True
    vplot_size_bin: int = 10
    vplot_pos_bin: int = 10
    vplot_size_min: int = 10
    vplot_size_max: int = 300
    vplot_log: bool = True
    vplot_smooth: float = 1.0
    layer: Optional[str] = None
    layers: Optional[List[str]] = None


class DerivedLayerExportRequest(BaseModel):
    """Materialize Footprint Analysis cart entries as reusable layer sidecars."""
    dataset_ids: List[str]
    groups: List[Dict]
    output_dir: str
    bundle_name: Optional[str] = None
    include_disabled: bool = False
    read_ids_by_dataset: Optional[Dict[str, List[str]]] = None
    max_reads: Optional[int] = None
    sample_seed: Optional[str] = None


class DerivedLayerLoadRequest(BaseModel):
    """Attach an existing `.fiberlayers` bundle to loaded datasets."""
    path: str
    dataset_ids: Optional[List[str]] = None


class FootprintRuleSaveRequest(BaseModel):
    """Save portable Footprint Analysis cart rules."""
    groups: List[Dict]
    output_dir: str
    bundle_name: Optional[str] = None
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    spanning: Optional[bool] = None
    dataset_ids: Optional[List[str]] = None
    sample_seed: Optional[str] = None


class FootprintRuleLoadRequest(BaseModel):
    """Load portable Footprint Analysis cart rules."""
    path: str


class SyncPeaksRequest(BaseModel):
    """Sync peaks from frontend."""
    chrom: str
    peaks: List[dict]


class ImportPeaksRequest(BaseModel):
    """Push a peak set from Python/Jupyter into the live browser."""
    peaks: List[dict]
    chrom: Optional[str] = None
    label: Optional[str] = None
    lock: bool = True
    select: bool = True
    replace_existing: bool = True


class JupyterPeakRulesRequest(BaseModel):
    """Push peak-rule settings from Python/Jupyter into the live browser."""
    rules: List[dict]
    lock: Optional[bool] = None
    clear_peaks: bool = True
    rescan: bool = False


def _feature_selection_update(value: Any) -> Any:
    """A change to the browser's one selection (selectedFeatures) from Python, kept a plain dict (it is queued as
    JSON): {"mode": "replace" | "add" | "remove", "refs": [...]}, refs being feature refs ({kind, source, id,
    dataset_id?, chrom?, start?, end?, label?, hub_hit?}) or hub hits ({set_id, hit_id, ...}); at most 500."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("feature_selection is {mode, refs}")
    mode = value.get("mode", "replace")
    if mode not in ("replace", "add", "remove"):
        raise ValueError("feature_selection mode is replace, add or remove")
    refs = value.get("refs", [])
    if not isinstance(refs, list) or not all(isinstance(r, dict) for r in refs):
        raise ValueError("feature_selection refs is a list of feature refs or hub hits")
    if len(refs) > 500:
        raise ValueError("feature_selection takes at most 500 refs")
    return {"mode": mode, "refs": refs}


FeatureSelectionUpdate = Annotated[Optional[Dict[str, Any]], BeforeValidator(_feature_selection_update)]


class JupyterBrowserSettingsRequest(BaseModel):
    """Push reproducibility/display settings from Python/Jupyter."""
    analysis_sample_seed: Optional[str] = None
    analysis_sample_count: Optional[int] = None
    display_sample_count: Optional[int] = None
    read_display_mode: Optional[str] = None
    all_reads_display_cap: Optional[int] = None
    background_read_cap: Optional[int] = None
    profile_read_cap: Optional[int] = None
    spanning_only: Optional[bool] = None
    peaks_locked: Optional[bool] = None
    peak_rules: Optional[List[dict]] = None
    selected_peaks: Optional[List[int]] = None
    peak_modes: Optional[dict] = None
    peaks_by_rule: Optional[dict] = None
    cluster_feature_rules: Optional[List[dict]] = None
    analysis_sort_rules: Optional[List[dict]] = None
    analysis_filter_rules: Optional[List[dict]] = None
    active_colormap: Optional[dict] = None
    cluster_method: Optional[str] = None
    cluster_k: Optional[int] = None
    # One cluster order for every panel ("shared", the browser's default) or each panel its own ("per-panel").
    cluster_order_scope: Optional[Literal["shared", "per-panel"]] = None
    small_footprint_threshold_bp: Optional[int] = None
    accessibility_threshold: Optional[float] = None
    # Cluster refill (hidden clusters fill the display from the whole working set) and its distance cutoff (0-1).
    cluster_refill: Optional[bool] = None
    cluster_refill_max_distance: Optional[float] = Field(None, ge=0, le=1)
    capture_regions: Optional[List[dict]] = None
    capture_padding: Optional[int] = None
    catalog: Optional[List[dict]] = None
    composite_tracks: Optional[List[dict]] = None
    saved_tracks: Optional[List[dict]] = None
    footprint_groups: Optional[List[dict]] = None
    selected_genes: Optional[List[dict]] = None
    transcription_state_filters: Optional[dict] = None
    primer_saved_primers: Optional[List[dict]] = None
    primer_mode: Optional[str] = None
    primer_cart_track_display: Optional[str] = None
    enabled_mod_types: Optional[dict] = None
    enabled_meta_profiles: Optional[dict] = None
    cached_layer_types: Optional[dict] = None
    legacy_layer_inference: Optional[bool] = None
    legacy_nuc_min_size: Optional[int] = None
    click_target_layer: Optional[str] = None
    footprint_analysis_layer: Optional[str] = None
    coacc_settings: Optional[dict] = None
    fill_read_height: Optional[bool] = None
    read_row_height: Optional[Any] = None
    show_coverage_histogram: Optional[bool] = None
    max_region_for_reads: Optional[int] = None
    show_genome_overview: Optional[bool] = None
    open_panel: Optional[str] = None
    close_panel: Optional[str] = None
    hidden_strip_panels: Optional[List[str]] = None
    # 3.1.1 parity. Read filters as the read track applies them: Min footprints (-1: "All reads, including
    # uncalled"), the footprint-quality gate, the duplicate and QC-fail toggles.
    min_footprints: Optional[int] = Field(None, ge=-1, le=100_000)
    min_fp_quality: Optional[int] = Field(None, ge=0, le=255)
    show_duplicate_reads: Optional[bool] = None
    show_qc_fail_reads: Optional[bool] = None
    # 3.2: Min footprints' auto-relax (an untouched default that hides every read of a dataset in view drops to 0).
    min_footprints_auto_relax: Optional[bool] = None
    # Per-viewer: list diagnostic layers in the layer list (display only; figures draw a named layer either way).
    show_diagnostic_layers: Optional[bool] = None
    # Per-viewer: where the minimized-panels bar sits (3.2): below the dataset panels (default) or above them.
    minimized_bar_position: Optional[Literal["below-datasets", "above-datasets"]] = None
    # The default metaprofile follows the Tracks layer toggles (True) or keeps its sources (False).
    metaprofile_follow_active_layers: Optional[bool] = None
    # Layer colours, layer key -> #rrggbb (null forgets one): the session's, merged (or replacing), and the saved
    # defaults (this computer's preferences).
    layer_color_overrides: Optional[Dict[str, Optional[str]]] = None
    replace_layer_color_overrides: Optional[bool] = None
    user_layer_colors: Optional[Dict[str, Optional[str]]] = None
    # Quantify a window (window, spec, axis, open_in), a PlotSpec to open in Plots, and the workspace.
    window_quant: Optional[Dict[str, Any]] = None
    plot: Optional[Dict[str, Any]] = None
    plots_region_sets: Optional[List[Dict[str, Any]]] = None
    # Set by the server in the merged summary: apply the follow switch before the toggles (summary-only tabs).
    metaprofile_follow_first: Optional[bool] = None
    workspace: Optional[Literal["browser", "plots", "hub"]] = None
    # Reverse the view (Flip to gene direction: reads and metaprofiles flip together).
    reversed: Optional[bool] = None
    # The Feature hub's tab (BrowserClient.set_hub_tab): any registered tab id; 3.1.1's 'hits' is 'sets'.
    hub_tab: Optional[str] = Field(None, max_length=48, pattern=r"^[a-z][a-z0-9-]*$")
    # The one selection (BrowserClient.select_classes / clear_feature_selection, HUB_32 P2): {"mode": "replace" |
    # "add" | "remove", "refs": [feature refs or hub hits]}. An empty list with "replace" clears it.
    feature_selection: Optional[FeatureSelectionUpdate] = None
    # Graph carriers (3.2): {"op": "select" | "filter" | "clear" | "split" | "settings", ...} from select_carriers,
    # filter_carriers, clear_carrier_filter, split_by_carrier and set_graph_quant (features/graphPanel/carriers).
    graph_carriers: Optional[Dict[str, Any]] = None
    # The Variants panel (3.2.1): {"op": "place", tab, view, find_kind, focus, policy} from set_variants_tab, or
    # {"op": "genotype", action: "group" | "split", title, result, group_keys} from group_by_genotype / split_by_genotype.
    variants: Optional[Dict[str, Any]] = None
    # The State rules tab (BrowserClient.set_state_rules, HUB_32 P5b): rules, anchorMode, kinds, pickedGenes,
    # bedPath, tablePath, path, run.
    state_rules: Optional[Dict[str, Any]] = None


class JupyterBrowserSettingsSnapshotRequest(JupyterBrowserSettingsRequest):
    """Current browser-side settings mirrored back for notebooks."""
    selected_peak_count: Optional[int] = None
    selected_read_ids: Optional[dict] = None
    active_quality_filters: Optional[List[dict]] = None
    session_manifest: Optional[dict] = None
    active_panels: Optional[List[dict]] = None
    cluster_assignments: Optional[dict] = None
    cluster_order: Optional[dict] = None
    read_sort_order: Optional[dict] = None
    plots_workspace: Optional[Dict[str, Any]] = None
    plots_gallery: Optional[List[dict]] = None
    meta_locus: Optional[Dict[str, Any]] = None
    # The Feature hub (BrowserClient.get_hub_state): tab, registered tabs, selection, the sets it lists.
    hub: Optional[Dict[str, Any]] = None
    # The graph Quantify card's settings and open insertion (BrowserClient.get_graph_quant).
    graph_quant: Optional[Dict[str, Any]] = None
    # The Variants panel's state (BrowserClient.get_variants_state): tab, find_kind, view, focus, policy, genotype, ...
    variants_state: Optional[Dict[str, Any]] = None
    # 3.2 Min footprints in the toolbar (BrowserClient.get_read_filters): the default, the auto-relax record and
    # what the filter hides over the read panels in view.
    min_footprints_default: Optional[int] = None
    min_footprints_relaxed: Optional[Dict[str, Any]] = None
    reads_hidden_by_min_footprints: Optional[Dict[str, Any]] = None


# ── Motif Search ────────────────────────────────────────────────────────────

class SequenceRegion(BaseModel):
    """A genomic region for sequence extraction."""
    chrom: str
    start: int
    end: int
    name: Optional[str] = None

class SequenceRequest(BaseModel):
    """Extract sequences for regions."""
    regions: List[SequenceRegion]
    strand: str = "+"
    extend: int = 0

class MotifSearchRequest(BaseModel):
    """Search for TF motifs in sequences."""
    regions: Optional[List[SequenceRegion]] = None
    motifs: Optional[List[str]] = None
    motif_ids: Optional[List[str]] = None
    custom_motifs: Optional[List[str]] = None
    threshold: float = 0.8
    extend: int = 0
    both_strands: bool = True

class CustomMotifRequest(BaseModel):
    """Register a custom PWM."""
    name: str
    counts: Dict[str, List[float]]

class CustomMotifFileRequest(BaseModel):
    """Load motifs from a file."""
    file_path: str
    format: str = "auto"


# ── Generic Signal Peak Detection ──────────────────────────────────────────

class DetectPeaksRequest(BaseModel):
    """Detect peaks from an arbitrary signal array."""
    signal: List[float]
    chrom: str
    start: int
    end: int
    label: str = ""
    min_distance_bp: int = 100
    min_width_bp: int = 80
    threshold_percentile: int = 30
    threshold_value: Optional[float] = None


# ── Annotation Overlays ─────────────────────────────────────────────────────

class ActivateAnnotationRequest(BaseModel):
    file_id: str

class AddAnnotationRequest(BaseModel):
    path: str
    label: Optional[str] = None
    dataset_ids: List[str] = []

class AnnotationFilterRequest(BaseModel):
    annotation_types: List[str]
    filter_mode: str = "has_any"
    chrom: str
    start: int
    end: int
    dataset_ids: List[str] = []
    sample_seed: Optional[str] = None

class AnnotationClusterRequest(BaseModel):
    peak_regions: List[Dict] = []
    annotation_types: List[str] = []
    method: str = "combinatorial"
    k: int = 5
    dataset_ids: List[str] = []
    chrom: str = ""
    start: int = 0
    end: int = 0
    sample_seed: Optional[str] = None
    # The reads each dataset's panels show (their read filter, split, branch, focus) and the reads hidden in them;
    # a notebook's read filter applies on the server (Codex round 3 #9).
    read_ids: Optional[Dict[str, List[str]]] = None
    exclude_read_ids: Optional[Dict[str, List[str]]] = None
    # Full per-dataset scope predicates (exactness, conjunctive filter_groups, union_scopes, exclusions; Round 35 M2).
    read_scopes: Optional[Dict[str, Dict[str, Any]]] = None

class AnnotationThresholdRequest(BaseModel):
    type_name: str
    threshold: float


# ── Orthogonal Tracks ───────────────────────────────────────────────────────

class TracksExportBody(BaseModel):
    track_indices: List[int]
    labels: Optional[List[str]] = None
    chrom: str
    start: int
    end: int
    bins: int = 2000

class TracksBatchBody(BaseModel):
    track_indices: List[int]
    chrom: str
    start: int
    end: int
    bins: int = 500
    annotation_filters: Optional[Dict[int, List[str]]] = None

class MotifSequenceRequest(BaseModel):
    sequence: str
    label: Optional[str] = None
    threshold: float = 0.85

class MotifFileRequest(BaseModel):
    file_path: str
    format: Optional[str] = None
    threshold: float = 0.8

class MotifPwmTrackRequest(BaseModel):
    name: str
    counts: Dict[str, List[float]]
    label: Optional[str] = None
    threshold: float = 0.85


class MotifJasparTrackRequest(BaseModel):
    matrix_ids: List[str]
    threshold: float = 0.85


# ── Contact Matrix / DAF-C ──────────────────────────────────────────────────

class APAPeaks(BaseModel):
    """Peak coordinates for APA analysis."""
    peaks: List[dict]


class FrameBlock(BaseModel):
    feature: int = Field(0, ge=0)
    frame: tuple[int, int]
    genomic: tuple[int, int]
    reverse: Optional[bool] = None


class RegionViewport(ClusterViewport):
    genome: Optional[str] = None
    reverse: bool = False
    blocks: list[FrameBlock]
    region_label: Optional[str] = None
    # The window's blocks run across a circular contig's origin: reads must cover the whole hull of each feature's
    # blocks (graph primary G0). Never inferred from block order, which mixed-orientation blocks make look wrapped.
    wraps_origin: bool = False


class RegionClusterRequest(ClusterAllRequest):
    viewports: list[RegionViewport]
    frame_id: Optional[str] = None
    digest: Optional[str] = None
    feature_geometry: Literal['crop'] = 'crop'
    balance_windows: bool = True
    member_specific_features: list[int] = Field(default_factory=list)
    # Frame positions sampled per feature (graph primary §2.5: a carrier-only feature continues its parent's 10 bp
    # grid); None: every 10 bp from 0, as before.
    sample_positions: Optional[list[list[int]]] = None


class CorrespondenceScanRequest(ScanPeaksRequest):
    viewports: list[RegionViewport]
    length: int = Field(gt=0, le=10_000_000)
