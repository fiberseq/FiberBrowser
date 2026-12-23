"""Endpoint orchestration helpers for clustering routes."""
from __future__ import annotations

from services.scoped_read_analysis import scoped_analysis

import contextvars
import json
import threading
import uuid
import hashlib
import time
from collections import OrderedDict
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence

_QUEUED_CLUSTER_GEN: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "_QUEUED_CLUSTER_GEN", default=None
)


def _start_cluster_generation(state) -> int:
    from services.workspace_generation import workspace_generation
    queued = _QUEUED_CLUSTER_GEN.get()
    return int(queued) if queued is not None else workspace_generation(state)

import numpy as np
import pandas as pd

from services.analysis_query import AnalysisReadQuery
from services.read_selection import cohort_read_id, read_matches_id_filter, with_graph_record_keys
from services.cluster_analysis import (
    MERGE_DEFAULT_ALPHA,
    compute_cluster_projection,
    dissolve_cluster_to_nearest,
    resolve_merge_threshold,
    run_autocull_on,
)
from services.cluster_assignment import cluster_compact_reads, cluster_reads
from services.clustering_features import extract_features_from_compact
from services.clustering_inputs import (
    active_peak_regions,
    cluster_modes_need_layer_qualities,
    cluster_modes_need_layers,
    cluster_modes_requested_layers,
    cluster_modes_need_methylation,
    collect_assigned_feature_rows,
    prefix_compact_read,
    split_prefixed_read_id,
)
from services.clustering_results import (
    assemble_assignment_array_results,
    count_cluster_assignments,
    assemble_cluster_all_results,
    merged_cluster_targets,
)
from services.diagnostics import env_flag_enabled, log_if_enabled
from services.peak_scanning import (
    LAYER_SOURCE_PREFIX,
    READ_SIGNAL_SOURCES,
    is_read_signal_source,
    scan_signal_layer_name,
    track_signal_index,
    remember_peak_regions,
    stored_peak_regions_for,
    build_peak_thresholds,
    compute_scan_counts,
    compute_scan_signal,
    DEFAULT_MAX_PEAK_WIDTH,
    detect_threshold_layers,
    downsample_signal_for_response,
    format_peak_scan_results,
    save_peak_scan_diagnostic_plot,
    scan_signal_from_counts,
    scan_signal_needs_layers,
    scan_signal_needs_methylation,
    smooth_scan_signal,
)
from services.read_metrics import (
    compact_reads_to_dataframe,
    filter_reads_covering_regions,
    normalize_sample_seed,
    random_state_from_seed,
    sample_by_coverage,
)
from services.query_params import resolve_dataset_ids
from services.dynamic_clustering import (
    assign_reads_to_centroids,
    assign_reads_to_cluster_patterns,
    compute_cluster_centroids_from_compact,
    compute_cluster_centroids_from_features,
)
from services.gene_annotations import get_gene_region_records
from services.working_sets import find_broad_cache_entry, iter_broad_reads_overlapping_viewport, make_layer_key
from services.read_quality_filters import active_quality_filters


CLUSTER_DIAGNOSTICS_ENV = "FIBERBROWSER_CLUSTER_DIAGNOSTICS"


def clustering_diagnostics_enabled() -> bool:
    return env_flag_enabled(CLUSTER_DIAGNOSTICS_ENV)


def log_clustering_diagnostic(message: str) -> None:
    log_if_enabled(CLUSTER_DIAGNOSTICS_ENV, message)


class EndpointTimings:
    """Small accumulator for endpoint phase timings."""

    def __init__(self) -> None:
        self.started_at = time.perf_counter()
        self.timings: Dict[str, float] = {}

    def add(self, name: str, started_at: float) -> None:
        self.timings[name] = self.timings.get(name, 0.0) + (time.perf_counter() - started_at)

    def attach(self, response: Dict[str, Any]) -> Dict[str, Any]:
        response["timings"] = {
            **{name: round(elapsed, 4) for name, elapsed in self.timings.items()},
            "total": round(time.perf_counter() - self.started_at, 4),
        }
        return response


def active_cluster_peaks(req, state, start: int, chrom: Optional[str] = None,
                         end: Optional[int] = None) -> tuple[list[list[int]], list[str]]:
    """Resolve active peak regions and modes for cluster_all."""
    stored = (stored_peak_regions_for(state, chrom, start, end)
              if chrom is not None and end is not None else (state.peak_regions or []))
    if req.peak_regions:
        peaks, peak_modes = active_peak_regions(req.peak_regions, start)

        mode_counts = {}
        for peak in req.peak_regions:
            mode_counts[peak.mode] = mode_counts.get(peak.mode, 0) + 1
        log_clustering_diagnostic(f"  Peak modes: {mode_counts}")

        if req.method in ("binary", "combinatorial") and "tf" in peak_modes:
            log_clustering_diagnostic(
                "  WARNING: TF mode not supported with combinatorial clustering, treating as accessibility"
            )
            peak_modes = ["accessibility" if mode == "tf" else mode for mode in peak_modes]
        return peaks, peak_modes

    if req.peak_indices:
        peaks = [stored[index] for index in req.peak_indices if index < len(stored)]
        return peaks, ["accessibility"] * len(peaks)

    return stored, ["accessibility"] * len(stored)


def build_cluster_jobs(chrom: str, dataset_ids: list[str], extra_chroms, state) -> list[tuple[str, str, str]]:
    """Build (chrom, dataset_id, result_key) jobs for joint clustering."""
    jobs = [(chrom, dataset_id, dataset_id) for dataset_id in dataset_ids]
    if extra_chroms:
        for extra_chrom in extra_chroms:
            extra_chrom_resolved = state.translate_chrom(extra_chrom)
            for dataset_id in dataset_ids:
                jobs.append((extra_chrom_resolved, dataset_id, f"{dataset_id}_{extra_chrom}"))
    return jobs


def empty_cluster_all_results(dataset_ids: list[str]) -> dict:
    return {
        dataset_id: {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}
        for dataset_id in dataset_ids
    }


def build_cluster_rule_context(state, chrom: str, start: int, end: int) -> dict[str, Any]:
    """Build genomic context used by cluster feature rules with label conditions."""
    gene_regions: list[tuple[int, int]] = []
    gene_regions_by_key: dict[str, list[tuple[int, int]]] = {}
    gtf_data = getattr(state, "gtf_data", None)
    if gtf_data:
        for record in get_gene_region_records(gtf_data, chrom, start, end):
            region = (int(record["start"]), int(record["end"]))
            gene_regions.append(region)
            if record.get("id"):
                gene_regions_by_key.setdefault(f"id:{record['id']}", []).append(region)
            if record.get("name"):
                gene_regions_by_key.setdefault(f"name:{str(record['name']).lower()}", []).append(region)
    from services.consensus_occupancy import clustering_class_resolver
    return {
        "resolve_footprint_class": clustering_class_resolver(state, chrom),
        "gene_regions": gene_regions,
        "gene_regions_by_key": gene_regions_by_key,
    }


def stored_cluster_peak_regions(
    state,
    dataset_ids: list[str],
    region_start: int,
) -> tuple[list[list[int]], list[str]]:
    """Return peak regions saved with the current clustering, if present."""
    peaks, peak_modes, _ = stored_cluster_setup(state, dataset_ids, region_start)
    return peaks, peak_modes


def _settings_signature(settings: dict) -> str:
    """A comparable form of a clustering's feature settings (rules, threshold)."""
    import json
    return json.dumps(
        {"rules": settings.get("cluster_feature_rules") or [],
         "threshold": settings.get("subnucleosomal_threshold")},
        sort_keys=True, default=str,
    )


def stored_cluster_setup(
    state,
    dataset_ids: list[str],
    region_start: int,
) -> tuple[list[list[int]], list[str], dict]:
    """The peaks saved with the current clustering and the feature settings
    (rules, threshold) it was built with, from the first clustered dataset."""
    for dataset_id in dataset_ids:
        dataset = state.get_dataset(dataset_id)
        stored = getattr(dataset, "cluster_peak_regions", None) if dataset else None
        if not stored:
            continue
        peaks: list[list[int]] = []
        peak_modes: list[str] = []
        for peak in stored:
            if not isinstance(peak, dict):
                continue
            mode = peak.get("mode", "accessibility")
            if mode == "off":
                continue
            if peak.get("start") is None or peak.get("end") is None:
                continue
            peaks.append([int(peak["start"]) - region_start, int(peak["end"]) - region_start])
            peak_modes.append(mode)
        if peaks:
            return peaks, peak_modes, dict(getattr(dataset, "cluster_feature_settings", None) or {})
    return [], [], {}


def assigned_cluster_feature_rows(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    sample_seed: str,
    assignments_by_dataset: dict,
):
    """Resolve peaks/query and collect feature rows for assigned-cluster endpoints."""
    initial_dataset_ids = resolve_dataset_ids(state, dataset_ids=req.dataset_ids)
    peaks, peak_modes = active_peak_regions(req.peak_regions, start)
    # Without explicit peaks, the stored clustering's peaks come with the feature
    # rules and threshold it was built with (a saved cluster rule's features are
    # all zero without its rules).
    stored_settings: dict = {}
    if not peaks:
        peaks, peak_modes, stored_settings = stored_cluster_setup(state, initial_dataset_ids, start)
    if not peaks:
        return None, peaks, peak_modes, ([], [], []), None
    feature_rules = stored_settings.get("cluster_feature_rules") or req.cluster_feature_rules
    threshold = stored_settings.get("subnucleosomal_threshold", req.subnucleosomal_threshold)
    # Molecule metric columns rank against the fit's cohort: the request's, else the stored clustering's.
    metric_cohort = getattr(req, "cluster_metric_cohort", None) or stored_settings.get("metric_cohort") or None

    query = AnalysisReadQuery.from_request(
        state,
        capability="clustering",
        lift_hap_by_dataset=getattr(req, "lift_hap_by_dataset", None),
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_ids=req.dataset_ids,
        read_ids_by_dataset=getattr(req, "read_ids", None),
        sample_seed=sample_seed,
        include_methylation=cluster_modes_need_methylation(peak_modes),
        include_layers=cluster_modes_need_layers(peak_modes),
        requested_layers=cluster_modes_requested_layers(peak_modes),
        include_layer_qualities=cluster_modes_need_layer_qualities(peak_modes, feature_rules),
    )
    cluster_rule_context = build_cluster_rule_context(state, query.chrom, start, end)

    rows = collect_assigned_feature_rows(
        state,
        query.dataset_ids,
        query.chrom,
        start,
        end,
        spanning,
        assignments_by_dataset,
        peaks,
        peak_modes,
        threshold,
        sample_seed,
        feature_rules,
        cluster_rule_context,
        query,
        **({"metric_cohort": metric_cohort} if metric_cohort else {}),
    )
    return query.dataset_ids, peaks, peak_modes, rows, query


def _active_quality_filters(state) -> list[dict]:
    return [
        filt
        for filt in active_quality_filters(state)
        if int(filt.get("min_value", 0) or 0) > 0
    ]


def _compute_scan_counts_from_broad_cache(
    *,
    state,
    query: AnalysisReadQuery,
    dataset_id: str,
    signal_source: str,
    region_width: int,
    exact_read_ids: bool = False,
) -> tuple[np.ndarray, np.ndarray, int] | None:
    """Compute peak-scan numerator/denominator counts from a broad read cache."""
    if (getattr(state, 'performance', {}).get('effective') == 'low'
            and getattr(state, 'max_working_reads', 0)
            and query.read_ids_for_dataset(dataset_id) is not None):
        # Explicit scopes are capped before decoding in Low memory, including
        # IDs absent from this viewport. Use the same selection on a warm scan.
        return None
    filters = _active_quality_filters(state)
    if filters and not (
        signal_source in {"accessibility", "tf_density"}
        and all(f.get("layer") in {"fire", "msp"} for f in filters)
    ):
        return None
    # FIRE/MSP quality gates change their overlay only, never the primary
    # footprint/gap intervals used by these two signals. Reuse the display's
    # cached cohort even when it did not load that hidden overlay. Otherwise
    # the default aq gate decodes the entire BAM again to scan a few shown IDs.
    if not hasattr(state, "_broad_cache"):
        return None

    layer_key = make_layer_key(query.include_layers, query.requested_layers)
    dataset = state.get_dataset(dataset_id)
    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.working_sets import effective_hide_uncalled, read_load_token, working_set_sample_level
    effective_min_footprints = (
        int(query.min_footprints or 0)
        if dataset is not None
        and getattr(dataset, "available_layers", {}).get("footprint", True)
        else 0
    )
    read_ids = query.read_ids_for_dataset(dataset_id)
    expected_level = working_set_sample_level(
        state, dataset, query.chrom, query.start, query.end, read_ids=read_ids,
    )
    expected_token = read_load_token(
        state, query.chrom, short_terminal_footprint_bp_for(state), sample_level=expected_level,
    )
    broad_reads, broad_key = find_broad_cache_entry(
        state,
        dataset_id,
        query.chrom,
        query.start,
        query.end,
        query.include_methylation,
        layer_key,
        time.time(),
        include_layer_qualities=query.include_layer_qualities,
        infer_legacy_layers=query.infer_legacy_layers,
        legacy_nuc_min_size=query.legacy_nuc_min_size,
        min_footprints=effective_min_footprints,
        load_token=expected_token,
        hide_uncalled=effective_hide_uncalled(dataset, query.hide_uncalled),
    )
    exact_ids = bool(exact_read_ids)
    used_sampled_cache = False
    if (broad_reads is None or broad_key is None) and read_ids and exact_ids:
        # The reads a panel shows, all in its sampled display load (a deep view):
        # scan them there (services/read_sampling.py). Require explicit exact_read_ids=True
        # so alias-aware scans never silently drop unsampled numeric-suffix siblings (Round 22 H1).
        from services.compact_read_loader import short_terminal_footprint_bp_for
        from services.working_sets import sampled_entry_with_reads
        broad_reads, broad_key = sampled_entry_with_reads(
            state, dataset, dataset_id, query.chrom, query.start, query.end, read_ids,
            query.include_methylation, layer_key, time.time(),
            include_layer_qualities=query.include_layer_qualities, infer_legacy_layers=query.infer_legacy_layers,
            legacy_nuc_min_size=query.legacy_nuc_min_size, min_footprints=effective_min_footprints,
            terminal_bp=short_terminal_footprint_bp_for(state),
            hide_uncalled=effective_hide_uncalled(dataset, query.hide_uncalled),
            exact_read_ids=True,
        )
        used_sampled_cache = broad_reads is not None and broad_key is not None
    if broad_reads is None or broad_key is None:
        return None

    viewport_offset = query.start - int(broad_key[2])
    read_id_set = set(read_ids) if read_ids is not None else None
    scan_reads: list[dict[str, Any]] = []

    from services.packed_reads import PackedReads, compact_read_bounds, select_read_ids
    from services.read_columns import IntColumn
    from services.read_selection import ordinary_filter_aliases, read_id_keys, read_matches_ordinary_filter, with_graph_record_keys
    exact_view = (
        read_id_set is None
        and int(broad_key[2]) == query.start
        and int(broad_key[3]) == query.end
        and not isinstance(broad_reads, PackedReads)
    )
    if read_id_set is not None:
        expanded_select = (
            set(with_graph_record_keys(read_id_set))
            if exact_ids
            else (set(with_graph_record_keys(read_id_set)) | ordinary_filter_aliases(read_id_set))
        )
        candidates = select_read_ids(broad_reads, expanded_select, aliases=(not exact_ids and not used_sampled_cache))
        exact_allowed = set(with_graph_record_keys(read_id_set))
        ord_aliases = None if exact_ids else ordinary_filter_aliases(exact_allowed)
    elif exact_view:
        candidates = broad_reads
        exact_allowed = None
        ord_aliases = None
    else:
        candidates = iter_broad_reads_overlapping_viewport(state, broad_reads, viewport_offset, viewport_offset + region_width)
        exact_allowed = None
        ord_aliases = None
    for read in candidates:
        intervals = read.get("intervals") or []
        if not intervals:
            continue
        if read_id_set is not None:
            if exact_ids:
                if not (read_id_keys(read) & exact_allowed):
                    continue
            elif not read_matches_ordinary_filter(read, exact_allowed, ord_aliases):
                continue
            bounds = compact_read_bounds(read)
            if bounds is None or bounds[1] <= viewport_offset or bounds[0] >= viewport_offset + region_width:
                continue
        elif exact_view:
            if type(intervals) is IntColumn and intervals.width is not None and intervals.width >= 2:
                arr = intervals.array
                if int(arr[:, 1].max()) <= 0 or int(arr[:, 0].min()) >= region_width:
                    bounds = compact_read_bounds(read)
                    if bounds is None or bounds[1] <= 0 or bounds[0] >= region_width:
                        continue
            else:
                bounds = compact_read_bounds(read)
                if bounds is None or bounds[1] <= 0 or bounds[0] >= region_width:
                    continue
        if query.spanning:
            if type(intervals) is IntColumn and intervals.width is not None and intervals.width >= 2:
                arr = intervals.array
                read_start = int(arr[0, 0]) - viewport_offset
                read_end = int(arr[-1, 1]) - viewport_offset
            else:
                read_start = int(intervals[0][0]) - viewport_offset
                read_end = int(intervals[-1][1]) - viewport_offset
            if read_start > 0 or read_end < region_width:
                continue
        scan_reads.append(read)

    if read_id_set is not None and not scan_reads:
        return np.zeros(region_width, dtype=np.float32), np.zeros(region_width, dtype=np.int32), 0
    # With no explicit read scope, the working set caps reads (stable sampling);
    # scanning more here would give different peaks than the same request run
    # cold. Leave capped scans to the working-set path.
    cap = int(getattr(state, "max_working_reads", 0) or 0)
    low_mem = (getattr(state, "performance", None) or {}).get("effective") == "low"
    if cap > 0 and (read_id_set is None or low_mem) and len(scan_reads) > cap:
        return None

    numerator, total_counts = compute_scan_counts(
        scan_reads,
        signal_source,
        region_width,
        coordinate_offset=viewport_offset,
    )
    return numerator, total_counts, len(scan_reads)


def _scan_track_signal_peaks(state, req, chrom: str, start: int, end: int, track_idx: int, perf_t0: float) -> Dict[str, Any]:
    """Peaks of a loaded signal track ('track:N'), found as the browser's Peaks
    panel finds them: the track binned over the view, then signal peak detection
    with the rule's minimum width and its lowest threshold."""
    from services.signal_peaks import detect_signal_peaks
    from services.tracks_endpoint import get_track_data_payload

    payload = get_track_data_payload(state, track_idx, chrom, start, end, bins=2000)
    if payload.get("error"):
        raise ValueError(f"Signal source track:{track_idx}: {payload['error']}")
    values = [float(v) if v is not None else 0.0 for v in payload.get("values") or []]
    peaks = detect_signal_peaks(
        values, start, end,
        min_width_bp=req.min_width,
        threshold_value=req.threshold_rare,
    ) if len(values) >= 3 else []
    peaks_list = [
        {**peak, "index": idx, "layer": 0}
        for idx, peak in enumerate(sorted(peaks, key=lambda p: p["start"]))
    ]
    remember_peak_regions(state, [[p["start"] - start, p["end"] - start] for p in peaks_list], chrom, start, end)
    result: Dict[str, Any] = {
        "peaks": peaks_list,
        "layer_info": [],
        "n_reads": 0,
        "mode": "Track",
        "server_elapsed_ms": round((time.perf_counter() - perf_t0) * 1000, 1),
        "server_timings": {},
    }
    if req.return_signal and values:
        result["signal"] = downsample_signal_for_response(np.asarray(values, dtype=np.float32), req.signal_bins)
    return result


@scoped_analysis
def run_scan_peaks_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    dataset_id: str | None,
    spanning: bool,
    notebook_filters_override: dict[str, list[str]] | None = None,
) -> Dict[str, Any]:
    """Run the shared `/api/scan_peaks` endpoint implementation."""
    wall_t0 = time.time()
    perf_t0 = time.perf_counter()
    server_timings: dict[str, float] = {}

    def phase_ms(started_at: float) -> float:
        return (time.perf_counter() - started_at) * 1000

    resolved_chrom = state.translate_chrom(chrom)
    region_width = end - start
    smooth_width = max(req.smooth_width, req.min_width)

    if region_width <= 0:
        return {
            "peaks": [],
            "layer_info": [],
            "n_reads": 0,
            "server_elapsed_ms": round(phase_ms(perf_t0), 1),
            "server_timings": {},
        }

    signal_source = req.signal_source or "accessibility"
    track_idx = track_signal_index(signal_source)
    if track_idx is not None:
        from services.server_activity import track_phase_or_activity
        with track_phase_or_activity("scan_peaks", "Scanning peaks…", state=state, phase="scanning track signal"):
            return _scan_track_signal_peaks(state, req, chrom, start, end, track_idx, perf_t0)
    if not is_read_signal_source(signal_source):
        raise ValueError(
            f"Unsupported peak scan signal source {signal_source!r}; use one of "
            f"{', '.join(sorted(READ_SIGNAL_SOURCES))}, 'layer:<name>' or 'track:<index>'"
        )
    custom_layer = (scan_signal_layer_name(signal_source)
                    if signal_source.startswith(LAYER_SOURCE_PREFIX) else None)

    log_clustering_diagnostic("\n=== SCAN PEAKS ===")
    log_clustering_diagnostic(f"Region: {resolved_chrom}:{start}-{end} ({region_width}bp)")
    scan_lift_hap = getattr(req, "lift_hap", None)
    scan_strand = getattr(req, "strand", None)
    raw_scan_ds = resolve_dataset_ids(state, dataset_id=dataset_id, dataset_ids=req.dataset_ids)
    query = AnalysisReadQuery.from_request(
        state,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_id=dataset_id,
        dataset_ids=req.dataset_ids,
        sample_seed=req.sample_seed,
        read_ids=req.read_ids,
        read_ids_by_dataset=req.read_ids_by_dataset,
        notebook_scope=True,
        notebook_filters_override=notebook_filters_override,
        lift_hap_by_dataset=({d: scan_lift_hap for d in raw_scan_ds} if scan_lift_hap else None),
        strand_by_dataset=({d: scan_strand for d in raw_scan_ds} if scan_strand else None),
        include_methylation=scan_signal_needs_methylation(req.signal_source) or bool(scan_strand),
        include_layers=scan_signal_needs_layers(req.signal_source),
        requested_layers=[custom_layer] if custom_layer else None,
        include_layer_qualities=False,
        capability="peaks",
    )
    resolved_chrom = query.chrom
    scan_dataset_ids = query.dataset_ids
    if not scan_dataset_ids:
        log_clustering_diagnostic("No datasets available!")
        # This scan found no peaks here: earlier peaks for this region no longer stand.
        remember_peak_regions(state, [], chrom, start, end)
        return {
            "peaks": [],
            "layer_info": [],
            "n_reads": 0,
            "server_elapsed_ms": round(phase_ms(perf_t0), 1),
            "server_timings": {},
        }

    log_clustering_diagnostic(f"Scanning {len(scan_dataset_ids)} dataset(s): {scan_dataset_ids}")
    from services.server_activity import track_phase_or_activity
    with track_phase_or_activity(
        "scan_peaks",
        f"Scanning peaks ({len(scan_dataset_ids)} panels)…" if len(scan_dataset_ids) > 1 else "Scanning peaks…",
        state=state,
        datasets=scan_dataset_ids,
        phase="loading reads",
    ) as _scan_act:
        return _run_scan_peaks_tracked(
            state=state, req=req, chrom=chrom, resolved_chrom=resolved_chrom, start=start, end=end,
            spanning=spanning, signal_source=signal_source,
            region_width=region_width, smooth_width=smooth_width, custom_layer=custom_layer,
            query=query, scan_dataset_ids=scan_dataset_ids, wall_t0=wall_t0, perf_t0=perf_t0,
            server_timings=server_timings, phase_ms=phase_ms, activity=_scan_act,
        )


def _run_scan_peaks_tracked(
    *, state, req, chrom, resolved_chrom, start, end, spanning, signal_source, region_width, smooth_width,
    custom_layer, query, scan_dataset_ids, wall_t0, perf_t0, server_timings, phase_ms, activity,
) -> Dict[str, Any]:

    scan_reads = []
    scan_numerators: list[np.ndarray] = []
    scan_totals: list[np.ndarray] = []
    n_reads = 0
    broad_scan_hits = 0
    direct_scan_hits = 0

    from services.background_work import checkpoint
    phase_t0 = time.perf_counter()
    from services.lift.joint import joint_dedup_datasets
    # Datasets whose shared molecules the joint policy deduplicates: their rows, never cached counts (Codex review,
    # group G).
    joint_rows = joint_dedup_datasets(state, query.dataset_ids) if len(query.dataset_ids) > 1 else set()
    req_scan_fg = getattr(req, "filter_groups", None)
    req_scan_us = getattr(req, "union_scopes", None)
    has_structured_scan = req_scan_fg is not None or req_scan_us is not None
    for ds_id in query.dataset_ids:
        checkpoint()  # a scan whose clients left stops between datasets
        from services.direct_read_projection import direct_scan_counts
        from services.lift.capability import is_lifted
        # A lifted dataset is scanned on its analysis cohort (target coordinates), never from display caches.
        lifted = is_lifted(state.datasets.get(ds_id))
        nb_ds = query.notebook_read_ids_for_dataset(ds_id)
        no_shortcut = (
            bool(getattr(req, "strand", None))
            or lifted
            or ds_id in joint_rows
            or has_structured_scan
            or nb_ds is not None
        )
        scan_exact_ids = bool(getattr(req, "exact_read_ids", False))
        direct_counts = None if no_shortcut else direct_scan_counts(state, query, ds_id, signal_source, exact_read_ids=scan_exact_ids)
        if direct_counts is not None:
            numerator, total_counts, ds_n_reads = direct_counts
            scan_numerators.append(numerator)
            scan_totals.append(total_counts)
            n_reads += ds_n_reads
            direct_scan_hits += 1
            continue
        broad_counts = None if no_shortcut else _compute_scan_counts_from_broad_cache(
            state=state,
            query=query,
            dataset_id=ds_id,
            signal_source=req.signal_source,
            region_width=region_width,
            exact_read_ids=scan_exact_ids,
        )
        if broad_counts is not None:
            numerator, total_counts, ds_n_reads = broad_counts
            scan_numerators.append(numerator)
            scan_totals.append(total_counts)
            n_reads += ds_n_reads
            broad_scan_hits += 1
            log_clustering_diagnostic(f"  Dataset {ds_id}: {ds_n_reads} reads from broad cache")
            continue

        scope = query._explicit_read_ids_for_dataset(ds_id) if lifted else None
        req_lift_hap = getattr(req, "lift_hap", None)
        req_strand = getattr(req, "strand", None)
        if has_structured_scan or (nb_ds is not None and not (lifted and scope is not None)):
            from services.read_selection import compile_scope_predicate, read_matches_compiled_scope, validate_scope_dict
            from services.working_sets import preserving_structured_read_scope
            explicit_ds = query._explicit_read_ids_for_dataset(ds_id)
            eff_fg = list(req_scan_fg) if req_scan_fg is not None else None
            if nb_ds is not None:
                eff_fg = [*(eff_fg or ()), [str(x) for x in nb_ds if x]]
            scan_scope_dict = validate_scope_dict({
                "read_ids": explicit_ds,
                "exact_read_ids": scan_exact_ids,
                "filter_groups": eff_fg,
                "union_scopes": req_scan_us,
            })
            compiled_scan_scope = compile_scope_predicate(scan_scope_dict)
            with preserving_structured_read_scope(scan_scope_dict):
                working_set = query.build_working_set(
                    state, ds_id, read_ids=None, exact_read_ids=False, ignore_query_read_ids=True,
                    lift_hap=req_lift_hap, strand=req_strand,
                )
            ds_reads = [r for r in working_set.reads if read_matches_compiled_scope(r, compiled_scan_scope)]
        elif lifted and scope is not None:
            # A lifted panel's shown reads name their molecules: a display row folds its supplementaries into its
            # primary's identity, so every row of a shown molecule is scanned (agy review, group E).
            # When exact_read_ids is requested, match ONLY exact placement/record keys so sibling placements
            # of the same molecule are never admitted (Round 37 H10).
            import json as _json
            from services.read_selection import compile_filter_groups, read_id_keys, read_matches_compiled_groups, with_graph_record_keys
            molecules, qnames = set(), set()
            for v in scope:
                v = str(v)
                if v.startswith(("lift-cohort:v1 ", "lift-record:v1 ")):
                    try:
                        parts = _json.loads(v.split(" ", 1)[1])
                        molecules.add(parts[0])
                        qnames.add(str(parts[1]))
                    except (ValueError, IndexError, TypeError):
                        pass
                else:
                    qnames.add(v)
            # Loaded by the shown molecules' QNAMEs (every record of each, supplementaries too, still a targeted
            # load that sampling cannot thin), then matched by exact placement or molecule (Codex review, group G round 2).
            working_set = query.build_working_set(
                state, ds_id, read_ids=sorted(qnames), ignore_query_read_ids=True,
                lift_hap=req_lift_hap, strand=req_strand,
            )
            if scan_exact_ids:
                exact_wanted = set(with_graph_record_keys(scope))
                ds_reads = [r for r in working_set.reads if bool(read_id_keys(r) & exact_wanted)]
            else:
                ds_reads = [r for r in working_set.reads if (r.get("live_lift") or {}).get("molecule") in molecules
                            or query.filter_reads_for_dataset(ds_id, [r])]
            if nb_ds is not None:
                compiled_nb = compile_filter_groups([[str(x) for x in nb_ds if x]])
                ds_reads = [r for r in ds_reads if read_matches_compiled_groups(r, compiled_nb)]
        else:
            working_set = query.build_working_set(
                state, ds_id, exact_read_ids=scan_exact_ids,
                lift_hap=req_lift_hap, strand=req_strand,
            )
            ds_reads = None
        if not working_set.reads:
            log_clustering_diagnostic(f"  Dataset {ds_id}: no reads")
            continue

        if ds_reads is None:
            if scan_exact_ids and query.read_ids_for_dataset(ds_id) is not None:
                from services.read_selection import read_id_keys
                exact_wanted = set(query.read_ids_for_dataset(ds_id) or ())
                ds_reads = [r for r in working_set.reads if bool(read_id_keys(r) & exact_wanted)]
            else:
                ds_reads = query.filter_reads_for_dataset(ds_id, working_set.reads)
        if ds_reads is not working_set.reads and len(ds_reads) != len(working_set.reads):
            log_clustering_diagnostic(
                f"  Dataset {ds_id}: {len(ds_reads)} specified reads "
                f"(from {len(working_set.reads)} in working set)"
            )
        else:
            log_clustering_diagnostic(
                f"  Dataset {ds_id}: {len(ds_reads)} reads "
                f"({working_set.total_spanning} total spanning)"
            )

        if getattr(req, "strand", None):
            from services.read_strand import filter_reads_by_strand, strand_calls
            ds_reads = filter_reads_by_strand(ds_reads, req.strand, strand_calls(state, ds_id))
        n_reads += len(ds_reads)
        scan_reads.extend({**r, "_consensus_dataset_id": ds_id} for r in ds_reads)
    server_timings["working_set_ms"] = phase_ms(phase_t0)
    if broad_scan_hits:
        server_timings["broad_scan_hits"] = float(broad_scan_hits)
    if direct_scan_hits:
        server_timings["direct_scan_hits"] = float(direct_scan_hits)

    if n_reads == 0:
        log_clustering_diagnostic("No reads found across any dataset!")
        remember_peak_regions(state, [], chrom, start, end)
        return {
            "peaks": [],
            "layer_info": [],
            "n_reads": 0,
            "server_elapsed_ms": round(phase_ms(perf_t0), 1),
            "server_timings": {name: round(elapsed, 1) for name, elapsed in server_timings.items()},
        }

    phase_t0 = time.perf_counter()
    if scan_reads and len({r["_consensus_dataset_id"] for r in scan_reads}) > 1:
        # Molecules shared by datasets: their joint policy (joint_dedup by_molecule keeps one row), as the
        # graph-column scan and clustering apply it (agy review, group E).
        from services.lift.joint import prepare_joint_cohort
        before = len(scan_reads)
        scan_reads, _joint = prepare_joint_cohort(state, scan_reads, sorted({r["_consensus_dataset_id"] for r in scan_reads}))
        n_reads -= before - len(scan_reads)
    if scan_reads:
        numerator, total_counts = compute_scan_counts(scan_reads, req.signal_source, region_width)
        scan_numerators.append(numerator)
        scan_totals.append(total_counts)
    if len(scan_numerators) == 1:
        numerator = scan_numerators[0]
        total_counts = scan_totals[0]
    else:
        numerator = np.sum(np.stack(scan_numerators, axis=0), axis=0, dtype=np.int64).astype(np.int32, copy=False)
        total_counts = np.sum(np.stack(scan_totals, axis=0), axis=0, dtype=np.int64).astype(np.int32, copy=False)
    signal = scan_signal_from_counts(numerator, total_counts)
    server_timings["signal_ms"] = phase_ms(phase_t0)
    phase_t0 = time.perf_counter()
    combined_signal = smooth_scan_signal(signal, smooth_width)
    server_timings["smooth_ms"] = phase_ms(phase_t0)

    log_clustering_diagnostic(
        f"Signal computation: {(server_timings['signal_ms'] + server_timings['smooth_ms']) / 1000:.3f}s"
    )
    log_clustering_diagnostic(
        f"Signal stats: max={combined_signal.max():.3f}, mean={combined_signal.mean():.3f}"
    )

    scan_result = None
    execution_note = None
    if signal_source in ('accessibility', 'tf_density') and getattr(req, 'execution_engine', 'scan') == 'scan':
        from services.scan.legacy_execution import native_inputs, run_peak_counts
        region = dict(chrom=resolved_chrom, start=start, end=end)
        scan_inputs, execution_note = native_inputs(state, dict(region, dataset_ids=list(query.dataset_ids)))
        if scan_inputs:
            params = {k: getattr(req, k) for k in ('min_width', 'min_reads', 'threshold_strong',
                'threshold_medium', 'threshold_weak', 'threshold_rare')}
            params.update(smooth_width=smooth_width,
                          max_peak_width=getattr(req, 'max_peak_width', DEFAULT_MAX_PEAK_WIDTH),
                          signal_source=signal_source, tier_rule=getattr(req, 'tier_rule', 'local'))
            scan_result = run_peak_counts(scan_inputs, region, numerator, total_counts, n_reads, params,
                population=dict(dataset_ids=list(query.dataset_ids), spanning=spanning,
                    sample_seed=req.sample_seed, read_ids_sha256=hashlib.sha256(
                        repr((req.read_ids, req.read_ids_by_dataset)).encode()).hexdigest(),
                    strand=getattr(req, 'strand', None)))
            combined_signal = scan_result['smoothed']

    thresholds = scan_result['thresholds'] if scan_result is not None else build_peak_thresholds(
        req.threshold_strong,
        req.threshold_medium,
        req.threshold_weak,
        req.threshold_rare,
        req.min_reads,
        n_reads,
    )
    log_clustering_diagnostic(
        f"Thresholds: strong={req.threshold_strong:.0%}, "
        f"medium={req.threshold_medium:.0%}, weak={req.threshold_weak:.0%}, "
        f"rare={req.threshold_rare:.0%}"
    )

    phase_t0 = time.perf_counter()
    broad_peaks: list[dict] = []
    if scan_result is not None:
        all_peaks, layer_info = scan_result['peaks'], scan_result['layer_info']
        broad_peaks = scan_result['broad']
    else:
        all_peaks, layer_info = detect_threshold_layers(
            combined_signal,
            total_counts,
            thresholds,
            req.min_width,
            req.min_reads,
            smooth_width,
            max_width=getattr(req, "max_peak_width", DEFAULT_MAX_PEAK_WIDTH),
            broad_out=broad_peaks,
        )
    server_timings["detect_ms"] = phase_ms(phase_t0)
    for info in layer_info:
        log_clustering_diagnostic(f"  Layer {info['layer']} ({info['label']}): {info['n_peaks']} peaks")

    log_clustering_diagnostic(f"Peak detection: {server_timings['detect_ms'] / 1000:.3f}s")

    from services.remote_access import current_request_is_remote
    from services.runtime import get_public_mode
    # A diagnostic PNG in /tmp: the owner's debugging aid, never for other devices or visitors.
    if req.save_plot and not current_request_is_remote() and not get_public_mode():
        save_peak_scan_diagnostic_plot(
            combined_signal,
            all_peaks,
            thresholds,
            resolved_chrom,
            start,
            end,
            n_reads,
        )

    phase_t0 = time.perf_counter()
    peaks_list = format_peak_scan_results(all_peaks, start)
    remember_peak_regions(state, [[peak["start"] - start, peak["end"] - start] for peak in peaks_list], chrom, start, end)
    server_timings["format_ms"] = phase_ms(phase_t0)

    log_clustering_diagnostic(f"\nTotal peaks: {len(peaks_list)} in {time.time()-wall_t0:.3f}s")
    log_clustering_diagnostic("=== END SCAN PEAKS ===\n")

    result = {
        "peaks": peaks_list,
        "execution_engine": 'scan:peaks' if scan_result is not None else 'legacy',
        "tier_rule": getattr(req, 'tier_rule', 'local') if scan_result is not None else 'window',
        **({"execution_note": execution_note} if execution_note else {}),
        "layer_info": layer_info,
        "n_reads": n_reads,
        # Above a tier's threshold but wider than max_peak_width: the view's
        # background accessibility, not peaks (not drawn, not clustered on).
        "broad_peaks": [
            {**peak, "start": int(start + peak["start"]), "end": int(start + peak["end"]),
             "width": int(peak["end"] - peak["start"])}
            for peak in broad_peaks
        ],
        "mode": "Fast",
        "server_timings": {name: round(elapsed, 1) for name, elapsed in server_timings.items()},
    }

    if req.return_signal and len(combined_signal) > 0:
        phase_t0 = time.perf_counter()
        result["signal"] = downsample_signal_for_response(combined_signal, req.signal_bins)
        result["server_timings"]["downsample_ms"] = round(phase_ms(phase_t0), 1)

    result["server_elapsed_ms"] = round(phase_ms(perf_t0), 1)
    return result


def without_refill_labels(state, assignments_by_dataset) -> tuple[dict, dict]:
    """The assignments a client sent, less the labels a live cluster refill added, when what it sent is that
    refill's live map (``cluster_refill_added``, while the stored map is still the one that pass wrote, and the
    client's labels for the dataset are exactly that map: Python ``get_clusters()``). Delete and Merge similar
    clusters act on the fit, so refill-only labels never become the fit (3.1.5 integration audit #2). Any other
    labels (the browser's fit, a fit restored locally) are used as sent. Returns (assignments, {dataset: the read
    ids left out}); the results leave those reads out too (a read the feature rows match by another name is not
    brought back)."""
    out: dict = {}
    stripped: dict = {}
    for ds_id, labels in (assignments_by_dataset or {}).items():
        labels = dict(labels or {})
        dataset = state.get_dataset(ds_id) if state is not None else None
        stored = getattr(dataset, "cluster_assignments", None)
        written, added = getattr(dataset, "cluster_refill_added", None) or (None, {})
        if (dataset is not None and added and stored is not None and written is stored
                and {str(k): int(v) for k, v in labels.items()} == {str(k): int(v) for k, v in stored.items()}):
            gone = {rid for rid, label in labels.items() if rid in added and int(added[rid]) == int(label)}
            labels = {rid: label for rid, label in labels.items() if rid not in gone}
            if gone:
                stripped[ds_id] = gone
        out[ds_id] = labels
    return out, stripped


def _leave_out_stripped(results: dict, stripped: dict, state) -> None:
    """Drop the reads ``without_refill_labels`` left out from an edit's results and the stored map it wrote."""
    for ds_id, gone in stripped.items():
        result = results.get(ds_id)
        if not result:
            continue
        kept = {rid: label for rid, label in result["assignments"].items() if rid not in gone}
        result["assignments"] = kept
        result["cluster_counts"] = {int(k): v for k, v in count_cluster_assignments(kept).items()}
        dataset = state.get_dataset(ds_id) if state is not None else None
        if dataset is not None:
            dataset.cluster_assignments = kept
            dataset.cluster_fit_revision = uuid.uuid4().hex


def run_dissolve_cluster_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
) -> Dict[str, Any]:
    """Run the shared `/api/dissolve_cluster` endpoint implementation."""
    from services.server_activity import track_activity
    ds_ids = list((getattr(req, "current_assignments", None) or {}).keys())
    with track_activity("cluster_fit", "Updating clusters…", state=state, datasets=ds_ids, phase="dissolving cluster"):
        return _run_dissolve_cluster_tracked(state=state, req=req, chrom=chrom, start=start, end=end, spanning=spanning)


def _run_dissolve_cluster_tracked(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
) -> Dict[str, Any]:
    from services.genome_loading import state_lock
    from services.workspace_generation import check_expected_generation
    start_gen = _start_cluster_generation(state)
    t0 = time.time()
    sample_seed = normalize_sample_seed(req.sample_seed)
    dissolve_id = req.cluster_to_dissolve
    log_clustering_diagnostic(f"Dissolving cluster {dissolve_id}")
    root = _staged_fits_root(state)
    # Use pre-queue tokens captured on request arrival before waiting on _cluster_state_lock
    # so a replacement while queued is always rejected (Round 29 H1), and snapshot ALL workspace
    # datasets so omitting optional dataset_ids never falsely rejects valid edits (Round 29 M1).
    pre_queue = _PRE_QUEUE_PUBLISH_TOKENS.get()
    initial_tokens = (
        dict(pre_queue) if pre_queue is not None
        else capture_workspace_publish_tokens(root)
    )
    current_assignments, stripped = without_refill_labels(state, req.current_assignments)

    dataset_ids, _peaks, _peak_modes, rows, _query = assigned_cluster_feature_rows(
        state=state,
        req=req,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        sample_seed=sample_seed,
        assignments_by_dataset=current_assignments,
    )
    if dataset_ids is None:
        return {"results": {}, **({"cohorts": _query.cohort_descriptions} if _query and _query.cohort_descriptions else {})}

    all_features, all_read_ids, all_assignments = rows
    if not all_features:
        return {"results": {}, **({"cohorts": _query.cohort_descriptions} if _query and _query.cohort_descriptions else {})}

    features = np.array(all_features, dtype=np.float32)
    assignments_arr = np.array(all_assignments, dtype=np.int32)

    new_assignments, dissolve_info = dissolve_cluster_to_nearest(
        features,
        assignments_arr,
        dissolve_id,
    )
    if not dissolve_info["changed"] and dissolve_info["reason"] == "no_reads":
        log_clustering_diagnostic(f"  Cluster {dissolve_id} has no reads, nothing to dissolve")
        return {"results": {}, **({"cohorts": _query.cohort_descriptions} if _query and _query.cohort_descriptions else {})}

    if not dissolve_info["changed"]:
        log_clustering_diagnostic("  No remaining clusters to reassign to")
        return {"results": {}, **({"cohorts": _query.cohort_descriptions} if _query and _query.cohort_descriptions else {})}

    # Reads of the dissolved cluster outside the window go where most of its
    # reads in the window went; every other read keeps its cluster.
    moved = new_assignments[assignments_arr == dissolve_id]
    targets, counts = np.unique(moved, return_counts=True) if moved.size else (np.array([]), np.array([]))
    remap = {int(dissolve_id): int(targets[np.argmax(counts)])} if moved.size else {}
    from services.background_work import checkpoint
    from services.genome_loading import state_lock
    edited_ds_ids = [ds_id for ds_id in dataset_ids if ds_id in current_assignments]
    with state_lock(root):
        checkpoint()
        check_expected_generation(state, start_gen, context="Dissolve cluster")
        if any(
            root.get_dataset(ds_id) is None or _dataset_scope_publish_token(root, ds_id) != initial_tokens.get(ds_id)
            for ds_id in edited_ds_ids
        ):
            return {
                "results": {}, "published": False, "stale": True, "sample_seed": sample_seed,
                "cohorts": _query.cohort_descriptions if _query else {},
            }
        results = assemble_assignment_array_results(
            all_read_ids=all_read_ids,
            assignments=new_assignments,
            dataset_ids=edited_ds_ids,
            state=state,
            base_assignments=current_assignments,
            remap=remap,
        )
        _leave_out_stripped(results, stripped, state)

    t1 = time.time()
    log_clustering_diagnostic(
        f"  Dissolved cluster {dissolve_id} ({dissolve_info['dissolved_count']} reads) "
        f"-> {len(dissolve_info['remaining_clusters'])} remaining clusters in {t1-t0:.2f}s"
    )

    return {"results": results, "sample_seed": sample_seed, "cohorts": _query.cohort_descriptions if _query else {}}


def merge_settings(req) -> Dict[str, Any]:
    """The "Merge by" settings a request asks for, resolved (for provenance)."""
    strategy = (getattr(req, "merge_strategy", None) or "cosine")
    threshold = resolve_merge_threshold(
        strategy, getattr(req, "merge_threshold", None), req.max_cosine_similarity)
    return {
        "strategy": strategy,
        "threshold": threshold,
        "alpha": float(getattr(req, "merge_alpha", MERGE_DEFAULT_ALPHA)),
        "min_fraction": float(req.min_fraction),
    }


def merge_kwargs(req) -> Dict[str, Any]:
    """Extra run_autocull_on arguments: none for plain cosine (as before)."""
    settings = merge_settings(req)
    if settings["strategy"] == "cosine" and getattr(req, "merge_threshold", None) is None:
        return {}
    return {"strategy": settings["strategy"], "threshold": settings["threshold"], "alpha": settings["alpha"]}


def run_auto_cull_clusters_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
) -> Dict[str, Any]:
    """Run the shared `/api/auto_cull_clusters` endpoint implementation."""
    from services.server_activity import track_activity
    ds_ids = list((getattr(req, "current_assignments", None) or {}).keys())
    with track_activity("cluster_fit", "Updating clusters…", state=state, datasets=ds_ids, phase="merging clusters"):
        return _run_auto_cull_clusters_tracked(state=state, req=req, chrom=chrom, start=start, end=end, spanning=spanning)


def _run_auto_cull_clusters_tracked(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
) -> Dict[str, Any]:
    from services.genome_loading import state_lock
    from services.workspace_generation import check_expected_generation
    start_gen = _start_cluster_generation(state)
    t0 = time.time()
    sample_seed = normalize_sample_seed(req.sample_seed)
    root = _staged_fits_root(state)
    pre_queue = _PRE_QUEUE_PUBLISH_TOKENS.get()
    initial_tokens = (
        dict(pre_queue) if pre_queue is not None
        else capture_workspace_publish_tokens(root)
    )
    current_assignments, stripped = without_refill_labels(state, req.current_assignments)

    dataset_ids, _peaks, _peak_modes, rows, _query = assigned_cluster_feature_rows(
        state=state,
        req=req,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        sample_seed=sample_seed,
        assignments_by_dataset=current_assignments,
    )
    if dataset_ids is None:
        return {"results": {}, "dissolved": [], **({"cohorts": _query.cohort_descriptions} if _query and _query.cohort_descriptions else {})}

    all_features, all_read_ids, all_assignments = rows
    if not all_features:
        return {"results": {}, "dissolved": [], **({"cohorts": _query.cohort_descriptions} if _query and _query.cohort_descriptions else {})}

    features = np.array(all_features, dtype=np.float32)
    assignments = np.array(all_assignments, dtype=np.int32)

    assignments, dissolved_clusters = run_autocull_on(
        features,
        assignments,
        min_fraction=req.min_fraction,
        max_cosine_similarity=req.max_cosine_similarity,
        **merge_kwargs(req),
    )
    for dissolved in dissolved_clusters:
        log_clustering_diagnostic(
            f"  Auto-cull: dissolved C{dissolved['cluster']} "
            f"({dissolved['count']} reads) - {dissolved['reason']}"
        )

    from services.background_work import checkpoint
    from services.genome_loading import state_lock
    edited_ds_ids = [ds_id for ds_id in dataset_ids if ds_id in current_assignments]
    with state_lock(root):
        checkpoint()
        check_expected_generation(state, start_gen, context="Merge clusters")
        if any(
            root.get_dataset(ds_id) is None or _dataset_scope_publish_token(root, ds_id) != initial_tokens.get(ds_id)
            for ds_id in edited_ds_ids
        ):
            return {
                "results": {}, "dissolved": [], "published": False, "stale": True, "sample_seed": sample_seed,
                "merge": merge_settings(req), "cohorts": _query.cohort_descriptions if _query else {},
            }
        results = assemble_assignment_array_results(
            all_read_ids=all_read_ids,
            assignments=assignments,
            dataset_ids=edited_ds_ids,
            state=state,
            base_assignments=current_assignments,
            remap=merged_cluster_targets(dissolved_clusters),
        )
        _leave_out_stripped(results, stripped, state)

    t1 = time.time()
    log_clustering_diagnostic(
        f"  Auto-cull complete: dissolved {len(dissolved_clusters)} clusters in {t1-t0:.2f}s"
    )

    return {"results": results, "dissolved": dissolved_clusters, "sample_seed": sample_seed,
            "merge": merge_settings(req), "cohorts": _query.cohort_descriptions if _query else {}}


def _fiberbrowser_version() -> str:
    try:
        from version import __version__

        return str(__version__)
    except Exception:  # pragma: no cover - version module always ships
        return ""


def empty_cluster_projection_result(req) -> Dict[str, Any]:
    return {
        "coords_x": [],
        "coords_y": [],
        "read_ids": [],
        "dataset_ids": [],
        "labels_before": [],
        "labels_after": None,
        "cluster_centroids_before": {},
        "cluster_centroids_after": None,
        "dissolved": [],
        "method": req.method,
        "variance_explained": None,
        "feature_dim": 0,
        "n_reads": 0,
        "strands": [],
        "alignment_strands": [],
        "embedded": None,
        "projection_params": None,
    }


def run_cluster_projection_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    notebook_filters_override: Optional[Mapping[str, Sequence[str]]] = None,
    exclude_read_ids_override: Optional[Mapping[str, Sequence[str]]] = None,
) -> Dict[str, Any]:
    """Run the shared `/api/cluster_projection` endpoint implementation."""
    from services.background_work import is_speculative_read
    from services.server_activity import track_phase_or_activity
    ds_ids = resolve_dataset_ids(state, dataset_ids=req.dataset_ids)
    with track_phase_or_activity(
        "cluster_fit", "Computing cluster projection…",
        state=state, datasets=ds_ids, phase=req.method,
        background=is_speculative_read(),
    ):
        return _run_cluster_projection_tracked(
            state=state, req=req, chrom=chrom, start=start, end=end, spanning=spanning,
            notebook_filters_override=notebook_filters_override,
            exclude_read_ids_override=exclude_read_ids_override,
        )


def _run_cluster_projection_tracked(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    notebook_filters_override: Optional[Mapping[str, Sequence[str]]] = None,
    exclude_read_ids_override: Optional[Mapping[str, Sequence[str]]] = None,
) -> Dict[str, Any]:
    t0 = time.time()
    sample_seed = normalize_sample_seed(req.sample_seed)
    projection_random_state = random_state_from_seed(sample_seed, "cluster_projection", req.method)

    chrom = state.translate_chrom(chrom)
    dataset_ids = resolve_dataset_ids(state, dataset_ids=req.dataset_ids)
    from services.lift.capability import require_for_ids
    require_for_ids(state, dataset_ids, "clustering")  # live-lift datasets: P2b
    if not dataset_ids:
        return {"error": "No datasets"}
    cluster_rule_context = build_cluster_rule_context(state, chrom, start, end)

    explicit_peaks = [(peak.start - start, peak.end - start) for peak in req.peak_regions if peak.mode != "off"]
    explicit_modes = [peak.mode for peak in req.peak_regions if peak.mode != "off"]

    all_features = []
    all_read_ids = []
    all_assignments = []
    # Per read: DAF strand (CT/GA from deamination marks, '' when unknown) and
    # alignment orientation (+/-), for the per-read export.
    all_strands: list[str] = []
    all_alignment: list[str] = []
    from services.read_strand import cached_read_strand, strand_calls
    # Without explicit peaks each dataset brings the peaks it was clustered on.
    # One projection needs one feature layout: the first clustered dataset's
    # peaks set it, and a dataset clustered at other peaks is left out (listed).
    shared_schema = None
    skipped_datasets: list[str] = []
    cohort_descriptions = {}

    assignment_overrides = req.cluster_assignments or {}
    for dataset_id in dataset_ids:
        dataset = state.get_dataset(dataset_id)
        # Prefer the frontend's active-branch assignments over the backend's
        # stored map so projection reflects the branch currently shown in the UI.
        # Explicit (even empty) overrides win; only an absent one falls back.
        override = assignment_overrides.get(dataset_id)
        assigned = override if override is not None else (dataset.cluster_assignments if dataset else None)
        if not dataset or not assigned:
            continue

        # Projecting the stored clustering (no explicit peaks): its own feature
        # rules and threshold describe how it was built, so they win.
        stored_settings = {}
        if explicit_peaks:
            peaks = explicit_peaks
            peak_modes = explicit_modes
        elif dataset.cluster_peak_regions:
            stored_settings = getattr(dataset, "cluster_feature_settings", None) or {}
            peaks = [
                (peak["start"] - start, peak["end"] - start)
                for peak in dataset.cluster_peak_regions
            ]
            peak_modes = [peak.get("mode", "accessibility") for peak in dataset.cluster_peak_regions]
            # The feature layout also depends on the rules (a cluster rule's
            # terms) and threshold the clustering was built with.
            schema = (tuple(peaks), tuple(peak_modes), _settings_signature(stored_settings))
            if shared_schema is None:
                shared_schema = schema
            elif schema != shared_schema:
                skipped_datasets.append(dataset_id)
                continue
        else:
            continue
        feature_mode = getattr(req, "feature_mode", None)
        if feature_mode:
            # The map's own input features: the same peaks, read through another mode.
            peak_modes = [feature_mode] * len(peaks)

        # DAF reads' strand (CT/GA, for the export) comes from their deamination
        # marks; without include_strands only strands already known are given.
        has_deam = bool(getattr(req, "include_strands", False)) and bool(
            (getattr(dataset, "available_layers", None) or {}).get("deam"))
        feature_rules = stored_settings.get("cluster_feature_rules") or req.cluster_feature_rules
        working_query = AnalysisReadQuery.from_request(
            state,
            capability="clustering",
            lift_hap_by_dataset=getattr(req, "lift_hap_by_dataset", None),
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            dataset_id=dataset_id,
            exclude_read_ids_by_dataset=exclude_read_ids_override,
            notebook_scope=True,
            notebook_filters_override=notebook_filters_override,
            sample_seed=sample_seed,
            include_methylation=cluster_modes_need_methylation(peak_modes) or has_deam,
            include_layers=cluster_modes_need_layers(peak_modes),
            requested_layers=cluster_modes_requested_layers(peak_modes),
            include_layer_qualities=cluster_modes_need_layer_qualities(peak_modes, feature_rules),
        )
        from services.cluster_sample import using_assigned_cluster_reads
        with using_assigned_cluster_reads():
            working_set = working_query.build_working_set(state, dataset_id, read_ids=list(assigned), exact_read_ids=True)
        if not working_set.reads:
            continue

        cohort_descriptions.update(working_query.cohort_descriptions)
        # (The id set built once, not per read: tens of thousands of refilled members took seconds; 3.1.5.)
        from services.read_selection import compile_filter_groups, read_id_keys, read_matches_compiled_groups, with_graph_record_keys
        assigned_ids = set(with_graph_record_keys(assigned))
        reads_to_use = [
            read for read in working_set.reads
            if bool(read_id_keys(read) & assigned_ids)
        ]
        # Enforce canonicalized exclusions on full row identities before projection (Round 41 M2).
        reads_to_use = working_query.without_excluded(dataset_id, reads_to_use)
        # Enforce active server-side notebook read filter on projected reads so /api/cluster_projection
        # never leaks reads outside the notebook restriction (Round 39 H11).
        nb_proj_ids = working_query.notebook_read_ids_for_dataset(dataset_id)
        if nb_proj_ids is not None:
            compiled_nb_proj = compile_filter_groups([[str(x) for x in nb_proj_ids if x]])
            reads_to_use = [read for read in reads_to_use if read_matches_compiled_groups(read, compiled_nb_proj)]
        if not reads_to_use:
            continue

        feature_kwargs = {}
        if feature_rules:
            feature_kwargs["cluster_feature_rules"] = feature_rules
            feature_kwargs["cluster_rule_context"] = cluster_rule_context
        threshold = stored_settings.get("subnucleosomal_threshold", req.subnucleosomal_threshold)
        # Molecule metric columns rank against the fit's cohort (the request's, else the stored clustering's), so
        # every dataset's reads rank as they did in the fit, not against this view's reads.
        metric_cohort = getattr(req, "cluster_metric_cohort", None) or stored_settings.get("metric_cohort")
        if metric_cohort:
            feature_kwargs["metric_cohort"] = metric_cohort
        features, read_ids, _, _ = extract_features_from_compact(
            # Saved footprint-class features look reads up by dataset and chromosome.
            [prefix_compact_read({**read, '_consensus_dataset_id': dataset_id, '_consensus_chrom': chrom}, dataset_id)
             for read in reads_to_use],
            peaks,
            start,
            step=10,
            subnucleosomal_threshold=threshold,
            peak_modes=peak_modes,
            **feature_kwargs,
        )

        if features.size == 0:
            continue
        # One projection needs one feature width; a dataset whose features
        # don't match the first one's is left out (listed) rather than crashing.
        if all_features and features.shape[1] != len(all_features[0]):
            skipped_datasets.append(dataset_id)
            continue

        reads_by_id = {cohort_read_id(read): read for read in reads_to_use}
        calls = strand_calls(state, dataset_id)
        for index, read_id in enumerate(read_ids):
            read_dataset_id, original_id = split_prefixed_read_id(read_id, dataset_id)
            all_features.append(features[index])
            all_read_ids.append((read_dataset_id, original_id))
            # (A graph run's labels are under record keys: graph features review.)
            label = assigned.get(original_id)
            if label is None:
                from services.lift.cohort import record_key
                rk = record_key(original_id)
                label = assigned.get(rk, -1) if rk else -1
            all_assignments.append(label)
            read = reads_by_id.get(original_id) or {}
            all_strands.append((cached_read_strand(read, calls) or "") if read else "")
            orientation = read.get("alignment_orientation")
            all_alignment.append("-" if orientation == "reverse" else "+" if orientation == "forward" else "")

    if not all_features:
        return {**empty_cluster_projection_result(req), "skipped_datasets": skipped_datasets}

    features = np.array(all_features, dtype=np.float32)
    labels_before = np.array(all_assignments, dtype=np.int32)

    t1 = time.time()
    method_requested = (req.method or "tsne").lower()
    tsne_info = None
    tsne_fallback_reason = None
    if method_requested == "tsne" and features.shape[0] >= 4:
        # Rows keyed by dataset and read: the same reads give the same map
        # whatever order they arrive in (services/read_projection.py).
        from services.read_projection import TSNE_MAX_READS, compute_tsne_map

        # The reads the map is laid out from (a refilled panel: the fit's members); the rest are placed on it.
        map_ids = getattr(req, "map_read_ids", None)
        embed = None
        if map_ids:
            from services.lift.cohort import record_key
            from services.read_selection import with_graph_record_keys
            # (Graph identities also name their records' linear rows.) A dataset without given reads is laid out
            # whole: a joint request may mix a refilled panel with an ordinary one.
            wanted = {ds: with_graph_record_keys(map(str, ids)) for ds, ids in map_ids.items()}
            embed = np.array([ds not in wanted or rid in wanted[ds] or (record_key(rid) or "\0") in wanted[ds]
                              for ds, rid in all_read_ids], dtype=bool)
        try:
            tsne_info = compute_tsne_map(
                features,
                random_state=projection_random_state,
                keys=[f"{ds}::{rid}" for ds, rid in all_read_ids],
                max_reads=getattr(req, "max_reads", None) or TSNE_MAX_READS,
                embed=embed,
            )
        except Exception as exc:
            # Too few distinct reads (or another t-SNE failure): PCA, and say why.
            tsne_fallback_reason = str(exc)
            log_clustering_diagnostic(f"  Projection: t-SNE failed ({exc}), falling back to PCA")
    if tsne_info is not None:
        coords, variance_explained, method_used = tsne_info["coords"], None, "tsne"
    else:
        coords, variance_explained, method_used = compute_cluster_projection(
            features,
            method="pca" if method_requested == "tsne" else method_requested,
            # The response is a 2D scatter (x, y, 2D centroids): at least two components.
            n_components=max(2, int(req.n_components)),
            random_state=projection_random_state,
        )
    t2 = time.time()
    log_clustering_diagnostic(
        f"  Projection ({method_used}): {features.shape[0]} reads x {features.shape[1]} features -> "
        f"{coords.shape[1]}D in {t2-t1:.2f}s"
    )

    def centroids_in_2d(labels: np.ndarray) -> Dict[str, list[float]]:
        out: Dict[str, list[float]] = {}
        for cluster in sorted(set(labels.tolist())):
            mask = labels == cluster
            if mask.any():
                mean = coords[mask].mean(axis=0)
                out[str(int(cluster))] = [float(mean[0]), float(mean[1])]
        return out

    centroids_before = centroids_in_2d(labels_before)

    labels_after = None
    centroids_after = None
    dissolved_log = []

    merge = merge_settings(req) if req.simulate_autocull else None
    if req.simulate_autocull:
        labels_after_arr, dissolved_log = run_autocull_on(
            features,
            labels_before.copy(),
            min_fraction=req.min_fraction,
            max_cosine_similarity=req.max_cosine_similarity,
            **merge_kwargs(req),
        )
        labels_after = [int(cluster) for cluster in labels_after_arr.tolist()]
        centroids_after = centroids_in_2d(labels_after_arr)
        log_clustering_diagnostic(f"  Dry-run autocull: dissolved {len(dissolved_log)} clusters")

    response = {
        "coords_x": [float(value) for value in coords[:, 0].tolist()],
        "coords_y": [float(value) for value in coords[:, 1].tolist()],
        "read_ids": [read_id for _, read_id in all_read_ids],
        "dataset_ids": [dataset_id for dataset_id, _ in all_read_ids],
        "labels_before": [int(cluster) for cluster in labels_before.tolist()],
        "labels_after": labels_after,
        "cluster_centroids_before": centroids_before,
        "cluster_centroids_after": centroids_after,
        "dissolved": dissolved_log,
        "method": method_used,
        "variance_explained": variance_explained,
        "feature_dim": int(features.shape[1]),
        "n_reads": int(features.shape[0]),
        "sample_seed": sample_seed,
        "projection_random_state": projection_random_state,
        "cohorts": cohort_descriptions,
        "skipped_datasets": skipped_datasets,
        "strands": all_strands,
        "alignment_strands": all_alignment,
        "embedded": [bool(v) for v in tsne_info["embedded"].tolist()] if tsne_info else None,
        # Everything that defines this map, for the export's header.
        "projection_params": {
            "fiberbrowser_version": _fiberbrowser_version(),
            "method": method_used,
            "random_state": projection_random_state,
            "sample_seed": sample_seed,
            "n_reads": int(features.shape[0]),
            "feature_dim": int(features.shape[1]),
            **({"feature_mode": req.feature_mode} if getattr(req, "feature_mode", None) else {}),
            **({
                "perplexity": tsne_info["perplexity"],
                "n_neighbors": tsne_info["n_neighbors"],
                "feature_digest": tsne_info["feature_digest"],
                "max_reads": tsne_info["max_reads"],
                "n_embedded": tsne_info["n_embedded"],
                **({"map_reads": "given (fit members)"} if tsne_info.get("map_restricted") else {}),
                "threads": tsne_info["threads"],
                "init": "pca",
                "learning_rate": "auto",
                "implementation": "scikit-learn TSNE (Barnes-Hut)",
            } if tsne_info else {}),
            "chrom": chrom,
            "start": int(start),
            "end": int(end),
            "seconds": round(t2 - t1, 3),
            # The "Merge by" rule the After merge preview used.
            **({
                "merge_strategy": merge["strategy"],
                "merge_threshold": merge["threshold"],
                "merge_alpha": merge["alpha"],
                "min_fraction": merge["min_fraction"],
            } if merge else {}),
            "cache_hit": bool(tsne_info and tsne_info["cache_hit"]),
            **({"fallback_reason": tsne_fallback_reason} if tsne_fallback_reason else {}),
        },
    }

    t3 = time.time()
    log_clustering_diagnostic(f"  Projection endpoint complete in {t3-t0:.2f}s")
    return response


def reference_label_map(reference, centroids) -> dict:
    """The renumbering that puts a fit's clusters on a reference fit's numbers (ClusterReference): one-to-one by least
    total centroid distance; clusters without a counterpart take next_id upwards. Empty: no reference, or centroids
    of another shape (another feature set)."""
    if reference is None or not centroids or not reference.centroids:
        return {}
    import numpy as np
    from scipy.optimize import linear_sum_assignment
    ref_ids = sorted(int(c) for c in reference.centroids)
    new_ids = sorted(int(c) for c in centroids)
    ref = np.asarray([reference.centroids[c] for c in ref_ids], dtype=float)
    new = np.asarray([centroids.get(c, centroids.get(str(c))) for c in new_ids], dtype=float)
    if ref.ndim != 2 or new.ndim != 2 or ref.shape[1] != new.shape[1]:
        return {}
    cost = np.linalg.norm(new[:, None, :] - ref[None, :, :], axis=2)
    rows, cols = linear_sum_assignment(cost)
    out = {new_ids[r]: ref_ids[c] for r, c in zip(rows, cols)}
    next_id = max([int(reference.next_id), *(c + 1 for c in ref_ids)])
    for c in new_ids:
        if c not in out:
            out[c] = next_id
            next_id += 1
    return out



def _staged_fits_root(state):
    """Resolve the base workspace state so secondary-genome shallow views share the same staged-fit bucket."""
    return getattr(state, "_genome_base", None) or state


_MAX_STAGED_RUNS = 8
_MAX_STAGED_HANDLES_PER_RUN = 128
_MAX_STAGED_HANDLES_TOTAL = 256
_STAGED_FIT_TTL_SEC = 600.0


def _expire_staged_cluster_runs_locked(root, now: Optional[float] = None) -> None:
    """Expire abandoned staged runs older than ``_STAGED_FIT_TTL_SEC`` (must hold ``state_lock(root)``)."""
    runs = root.__dict__.get("_staged_cluster_runs")
    if not runs:
        return
    run_times = root.__dict__.get("_staged_cluster_run_times")
    if not isinstance(run_times, dict):
        return
    ts = time.time() if now is None else float(now)
    for old_key in [k for k in list(runs) if ts - float(run_times.get(k, ts)) > _STAGED_FIT_TTL_SEC]:
        runs.pop(old_key, None)
        run_times.pop(old_key, None)


def _stage_cluster_fit(
    state,
    tokens: dict[str, str],
    apply_fn,
    *,
    run_id: Optional[str] = None,
) -> str:
    """Stage a publish=False cluster_all fit in a run-grouped bounded LRU on the base workspace state.
    Grouping by ``run_id`` ensures a multi-round run never evicts its own earlier handles; oversized
    single runs fail explicitly instead of silently evicting handle #1, and abandoned runs expire or
    are evicted as complete units."""
    from collections import OrderedDict
    from fastapi import HTTPException
    from services.genome_loading import state_lock
    root = _staged_fits_root(state)
    staged_id = uuid.uuid4().hex
    run_key = str(run_id) if run_id else staged_id
    now = time.time()
    with state_lock(root):
        runs = root.__dict__.setdefault("_staged_cluster_runs", OrderedDict())
        run_times = root.__dict__.setdefault("_staged_cluster_run_times", {})
        _expire_staged_cluster_runs_locked(root, now)
        run_bucket = runs.setdefault(run_key, OrderedDict())
        if len(run_bucket) >= _MAX_STAGED_HANDLES_PER_RUN:
            raise HTTPException(
                status_code=400,
                detail=f"Clustering exceeded the per-run staging limit ({_MAX_STAGED_HANDLES_PER_RUN} rounds).",
            )
        # Snapshot notebook-filter digests alongside dataset tokens so staged commits reject
        # notebook scope changes while rollback ownership validation stays decoupled (Round 35 H1).
        nb_digests = {
            ds_id: (_token_notebook_part(tok) if "|nb:" in str(tok) else _notebook_filter_digest(ds_id))
            for ds_id, tok in tokens.items()
        }
        run_bucket[staged_id] = {
            "tokens": dict(tokens),
            "notebook_digests": nb_digests,
            "apply": apply_fn,
            "present_labels": frozenset(int(c) for c in (getattr(apply_fn, "_present_labels", None) or ()) if int(c) >= 0),
        }
        run_bucket.move_to_end(staged_id)
        runs.move_to_end(run_key)
        run_times[run_key] = now
        # Enforce distinct-run cap and workspace-wide handle budget by evicting oldest OTHER complete runs.
        while len(runs) > _MAX_STAGED_RUNS:
            oldest_key = next(iter(runs))
            if oldest_key == run_key:
                break
            runs.pop(oldest_key, None)
            run_times.pop(oldest_key, None)
        while sum(len(b) for b in runs.values()) > _MAX_STAGED_HANDLES_TOTAL and len(runs) > 1:
            oldest_key = next(iter(runs))
            if oldest_key == run_key:
                break
            runs.pop(oldest_key, None)
            run_times.pop(oldest_key, None)
    return staged_id


_SNAPSHOT_ABSENT = object()
_DATASET_CLUSTER_SNAPSHOT_FIELDS = (
    "cluster_assignments",
    "cluster_fit_id",
    "cluster_fit_revision",
    "sorted_indices",
    "cluster_element_info",
    "cluster_peak_regions",
    "cluster_feature_settings",
    "cluster_preparation_sampling",
    "cluster_refill_added",
    "cluster_refill_meta",
    "cluster_model",
    "cluster_is_preview",
    "cluster_fit_sampled",
)


def _snapshot_dataset_cluster_state(dataset) -> dict:
    snap = {}
    current_assignments = getattr(dataset, "cluster_assignments", None)
    written_refill, added_refill = getattr(dataset, "cluster_refill_added", None) or (None, {})
    refill_owned = bool(written_refill is current_assignments and isinstance(current_assignments, dict) and added_refill)
    snap["_refill_owned"] = refill_owned
    snap["_refill_added"] = dict(added_refill) if refill_owned else None
    for field in _DATASET_CLUSTER_SNAPSHOT_FIELDS:
        if hasattr(dataset, field):
            val = getattr(dataset, field)
            if field == "cluster_assignments" and isinstance(val, dict):
                val = dict(val)
            snap[field] = val
        else:
            snap[field] = _SNAPSHOT_ABSENT
    return snap


def _restore_dataset_cluster_state(dataset, snap: dict) -> None:
    next_rev = int(getattr(dataset, "cluster_fit_revision", 0) or 0) + 1
    restored_assignments = None
    for field in _DATASET_CLUSTER_SNAPSHOT_FIELDS:
        if field == "cluster_fit_revision":
            continue
        val = snap.get(field, _SNAPSHOT_ABSENT)
        if val is _SNAPSHOT_ABSENT:
            if hasattr(dataset, field):
                try:
                    delattr(dataset, field)
                except Exception:
                    setattr(dataset, field, None)
        else:
            if field == "cluster_assignments" and isinstance(val, dict):
                restored_assignments = dict(val)
                setattr(dataset, field, restored_assignments)
            else:
                setattr(dataset, field, val)
    # Preserve object-identity ownership of cluster_refill_added so temporary dynamic/refill labels
    # are never promoted to permanent assignments after rollback (Round 24 H1).
    if snap.get("_refill_owned") and restored_assignments is not None:
        dataset.cluster_refill_added = (restored_assignments, dict(snap.get("_refill_added") or {}))
    # Strictly advance cluster_fit_revision so stale staged tokens or receipts never match the rolled-back state.
    dataset.cluster_fit_revision = next_rev


def _receipt_post_tokens(receipt_entry) -> tuple[dict[str, str], bool]:
    if isinstance(receipt_entry, dict) and "post_tokens" in receipt_entry:
        return receipt_entry["post_tokens"], bool(receipt_entry.get("rolled_back"))
    return receipt_entry, False


def _all_staged_handles_unconsumed_locked(root, staged_ids: list[str]) -> bool:
    runs = root.__dict__.get("_staged_cluster_runs") or {}
    if not runs or not staged_ids:
        return False
    for sid in staged_ids:
        if not any(sid in rbucket for rbucket in runs.values()):
            return False
    return True


def _pop_unconsumed_staged_handles_locked(root, staged_ids: list[str]) -> bool:
    runs = root.__dict__.get("_staged_cluster_runs") or {}
    run_times = root.__dict__.get("_staged_cluster_run_times") or {}
    all_present = _all_staged_handles_unconsumed_locked(root, staged_ids)
    for sid in staged_ids:
        for rkey in list(runs):
            rbucket = runs.get(rkey)
            if rbucket is not None and sid in rbucket:
                rbucket.pop(sid, None)
                if not rbucket:
                    runs.pop(rkey, None)
                    run_times.pop(rkey, None)
                break
    return all_present


def _check_staged_commit_receipt_locked(root, staged_ids: list[str]) -> dict:
    if not staged_ids:
        return {
            "results": {}, "committed": False, "still_current": False, "superseded": False,
            "partially_current": False, "still_current_datasets": [], "superseded_datasets": [],
            "rolled_back": False, "revoked": False, "finalized": False, "found": False,
            "never_committed": False, "unknown": False,
        }
    receipt_key = tuple(staged_ids)
    receipts = root.__dict__.get("_committed_staged_fit_receipts")
    if not receipts or receipt_key not in receipts:
        never_committed = _all_staged_handles_unconsumed_locked(root, staged_ids)
        return {
            "results": {}, "committed": False, "still_current": False, "superseded": False,
            "partially_current": False, "still_current_datasets": [], "superseded_datasets": [],
            "rolled_back": False, "revoked": False, "finalized": False, "found": False,
            "never_committed": never_committed, "unknown": not never_committed,
        }
    entry = receipts[receipt_key]
    post_tokens, rolled_back = _receipt_post_tokens(entry)
    validated_tokens = (entry.get("validated_tokens") if isinstance(entry, dict) else None) or {}
    effective_tokens = {**validated_tokens, **post_tokens} if (validated_tokens or post_tokens) else {}
    revoked = bool(entry.get("revoked")) if isinstance(entry, dict) else False
    finalized = bool(entry.get("finalized")) if isinstance(entry, dict) else False
    if rolled_back:
        still_current_ds: list[str] = []
        superseded_ds = list(effective_tokens.keys())
        still_current = False
        partially_current = False
    else:
        # Check the UNION of validated and mutated dataset tokens (giving updated post_tokens
        # precedence) so mixed main-panel + copy-panel receipts detect stale copy-panel datasets,
        # while rollback ownership stays restricted to mutated post_tokens (Round 27 M1).
        still_current_ds = [
            ds_id for ds_id, expected_tok in effective_tokens.items()
            if _dataset_publish_token(root, ds_id) == expected_tok
        ]
        superseded_ds = [ds_id for ds_id in effective_tokens if ds_id not in still_current_ds]
        still_current = len(still_current_ds) == len(effective_tokens)
        mutated_still_current = [
            ds_id for ds_id, expected_tok in post_tokens.items()
            if _dataset_publish_token(root, ds_id) == expected_tok
        ]
        partially_current = (not still_current) and len(mutated_still_current) > 0
    return {
        "results": {},
        "committed": bool(still_current),
        "still_current": bool(still_current),
        "superseded": not still_current,
        "partially_current": bool(partially_current),
        "still_current_datasets": still_current_ds,
        "superseded_datasets": superseded_ds,
        "rolled_back": bool(rolled_back),
        "revoked": revoked,
        "finalized": finalized,
        "found": True,
        "never_committed": revoked,
        "unknown": False,
    }


def _check_staged_commit_receipt(state, staged_ids: list[str]) -> dict:
    """Non-mutating lookup of whether ``staged_ids`` was previously committed and is still current on the workspace."""
    from services.genome_loading import state_lock
    root = _staged_fits_root(state)
    with state_lock(root):
        return _check_staged_commit_receipt_locked(root, staged_ids)


_MAX_STAGED_RECEIPTS = 16
_MAX_PREDECESSOR_DEPTH = 4


def _detach_evicted_receipt_locked(receipts, evicted_key) -> None:
    for entry in receipts.values():
        if not isinstance(entry, dict):
            continue
        preds = entry.get("predecessors")
        if isinstance(preds, dict):
            for ds_id, pred_key in list(preds.items()):
                if pred_key == evicted_key:
                    preds[ds_id] = None


def _prune_staged_receipts_locked(root, receipts) -> None:
    """Bound retained rollback state (Round 25 M4 + Round 26 M7):
    1. Always protect unfinalized active-owner head receipts so commits on dataset B never evict A's live receipt.
    2. Bound each dataset's unfinalized predecessor chain to ``_MAX_PREDECESSOR_DEPTH`` and total receipts
       to ``max(_MAX_STAGED_RECEIPTS, len(head_protected))``, evicting finalized/rolled-back/obsolete receipts first
       so ordinary repeated fits never retain unbounded snapshots."""
    if len(receipts) <= _MAX_STAGED_RECEIPTS:
        return
    head_protected: set = set()
    chain_protected: set = set()
    for rkey, entry in receipts.items():
        if not isinstance(entry, dict) or entry.get("rolled_back") or entry.get("finalized"):
            continue
        post_tokens = entry.get("post_tokens") or {}
        if any(_dataset_publish_token(root, ds_id) == tok for ds_id, tok in post_tokens.items()):
            head_protected.add(rkey)
            # Protect a bounded overlapping-rollback predecessor chain per active head.
            frontier = [(rkey, 0)]
            while frontier:
                cur, depth = frontier.pop()
                if cur in chain_protected:
                    continue
                chain_protected.add(cur)
                if depth >= _MAX_PREDECESSOR_DEPTH:
                    continue
                cur_entry = receipts.get(cur)
                if isinstance(cur_entry, dict) and not cur_entry.get("finalized"):
                    for pred_key in (cur_entry.get("predecessors") or {}).values():
                        if pred_key and pred_key in receipts and pred_key not in chain_protected:
                            pred_e = receipts.get(pred_key)
                            if isinstance(pred_e, dict) and not pred_e.get("finalized") and not pred_e.get("rolled_back"):
                                frontier.append((pred_key, depth + 1))
    # Pass 1: evict receipts outside the protected heads + bounded predecessor chains.
    for rkey in list(receipts):
        if len(receipts) <= _MAX_STAGED_RECEIPTS:
            break
        if rkey not in chain_protected:
            receipts.pop(rkey, None)
            _detach_evicted_receipt_locked(receipts, rkey)
    # Pass 2: if still over cap, evict oldest non-head predecessors while preserving all live head owners.
    if len(receipts) > _MAX_STAGED_RECEIPTS:
        for rkey in list(receipts):
            if len(receipts) <= _MAX_STAGED_RECEIPTS:
                break
            if rkey not in head_protected:
                receipts.pop(rkey, None)
                _detach_evicted_receipt_locked(receipts, rkey)


def _finalize_staged_cluster_fits(state, staged_ids: list[str]) -> dict:
    """Mark an accepted committed staged fit as finalized, freeing its rollback snapshot and detaching
    obsolete predecessor links (Round 26 M7)."""
    from services.genome_loading import state_lock
    if not staged_ids:
        return {"results": {}, "finalized": False}
    root = _staged_fits_root(state)
    receipt_key = tuple(staged_ids)
    with state_lock(root):
        receipts = root.__dict__.get("_committed_staged_fit_receipts")
        if not receipts or receipt_key not in receipts:
            return {"results": {}, "finalized": False}
        entry = receipts[receipt_key]
        if not isinstance(entry, dict) or entry.get("rolled_back"):
            return {"results": {}, "finalized": False}
        entry["finalized"] = True
        entry["snapshots"] = None
        entry["predecessors"] = {}
        active_owners = root.__dict__.get("_staged_active_receipt_owner")
        if isinstance(active_owners, dict):
            for ds_id, (owner_key, _tok) in list(active_owners.items()):
                if owner_key == receipt_key:
                    active_owners.pop(ds_id, None)
        _prune_staged_receipts_locked(root, receipts)
    return {"results": {}, "finalized": True}


def _rollback_staged_cluster_fits(state, staged_ids: list[str]) -> dict:
    """Conditionally restore each still-owned dataset to its pre-commit fit under state_lock while:
    - skipping datasets already removed or superseded by a newer fit (Round 24 H2),
    - splicing cancelled superseded fits out of later rollback snapshots AND updating predecessor
      ownership tokens when restoring a predecessor so overlapping rollbacks in any order never
      resurrect a cancelled fit (Round 25 H2), and
    - explicitly reporting unknown/evicted receipts instead of silently claiming clean cancellation (Round 25 M4)."""
    from collections import OrderedDict
    from services.genome_loading import state_lock
    if not staged_ids:
        return {
            "results": {}, "rolled_back": False, "already_rolled_back": False,
            "rolled_back_datasets": [], "skipped_datasets": [], "unknown": False, "clean": True,
        }
    root = _staged_fits_root(state)
    receipt_key = tuple(staged_ids)
    with state_lock(root):
        receipts = root.__dict__.setdefault("_committed_staged_fit_receipts", OrderedDict())
        if receipt_key not in receipts:
            _expire_staged_cluster_runs_locked(root)
            if _pop_unconsumed_staged_handles_locked(root, staged_ids):
                # Record a revoked tombstone receipt so any delayed commit or retry sees
                # confirmed revocation and can never publish the cancelled handles (Round 27 H2).
                receipts[receipt_key] = {
                    "post_tokens": {},
                    "validated_tokens": {},
                    "snapshots": None,
                    "predecessors": {},
                    "rolled_back": True,
                    "revoked": True,
                    "finalized": False,
                    "rolled_back_datasets": [],
                    "skipped_datasets": [],
                }
                receipts.move_to_end(receipt_key)
                _prune_staged_receipts_locked(root, receipts)
                return {
                    "results": {}, "rolled_back": False, "already_rolled_back": False,
                    "rolled_back_datasets": [], "skipped_datasets": [],
                    "never_committed": True, "revoked": True, "unknown": False, "clean": True,
                }
            return {
                "results": {}, "rolled_back": False, "already_rolled_back": False,
                "rolled_back_datasets": [], "skipped_datasets": [],
                "never_committed": False, "revoked": False, "unknown": True, "clean": False,
            }
        entry = receipts[receipt_key]
        if not isinstance(entry, dict) or "post_tokens" not in entry:
            return {
                "results": {}, "rolled_back": False, "already_rolled_back": False,
                "rolled_back_datasets": [], "skipped_datasets": [], "unknown": True, "clean": False,
            }
        if entry.get("rolled_back"):
            prev_rb = sorted(entry.get("rolled_back_datasets") or ())
            prev_sk = sorted(entry.get("skipped_datasets") or ())
            return {
                "results": {},
                "rolled_back": bool(prev_rb),
                "already_rolled_back": True,
                "revoked": bool(entry.get("revoked")),
                "rolled_back_datasets": prev_rb,
                "skipped_datasets": prev_sk,
                "unknown": False,
                "clean": True,
            }
        if entry.get("finalized"):
            # Finalized receipts have discarded their pre-commit snapshot and cannot be restored;
            # reject rollback explicitly and preserve committed status (Round 27 M2).
            return {
                "results": {},
                "rolled_back": False,
                "already_rolled_back": False,
                "finalized": True,
                "rolled_back_datasets": [],
                "skipped_datasets": sorted((entry.get("post_tokens") or {}).keys()),
                "unknown": False,
                "clean": False,
            }
        snapshots = entry.get("snapshots") or {}
        predecessors = entry.get("predecessors") or {}
        active_owners = root.__dict__.setdefault("_staged_active_receipt_owner", {})
        rolled_back_ds: list[str] = []
        skipped_ds: list[str] = []
        for ds_id, expected_tok in entry["post_tokens"].items():
            snap = snapshots.get(ds_id)
            pred_key = predecessors.get(ds_id)
            if snap is not None and _dataset_publish_token(root, ds_id) == expected_tok:
                ds = root.get_dataset(ds_id)
                if ds is not None:
                    _restore_dataset_cluster_state(ds, snap)
                    restored_tok = _dataset_publish_token(root, ds_id)
                    # If we restored an uncancelled predecessor receipt, transfer ownership back to it
                    # under the new monotonic revision token so a later rollback of that predecessor works (Round 25 H2).
                    pred_entry = receipts.get(pred_key) if pred_key else None
                    if (
                        isinstance(pred_entry, dict)
                        and not pred_entry.get("rolled_back")
                        and ds_id in (pred_entry.get("post_tokens") or {})
                    ):
                        pred_entry["post_tokens"][ds_id] = restored_tok
                        active_owners[ds_id] = (pred_key, restored_tok)
                    elif active_owners.get(ds_id, (None, None))[0] == receipt_key:
                        active_owners.pop(ds_id, None)
                    rolled_back_ds.append(ds_id)
                else:
                    skipped_ds.append(ds_id)
            else:
                # This commit was superseded on ds_id: splice it out of any later receipt's snapshot
                # so rolling back the later commit skips this cancelled fit and restores our snapshot (Round 25 H2).
                if snap is not None:
                    for other_key, other_entry in receipts.items():
                        if other_key == receipt_key or not isinstance(other_entry, dict) or other_entry.get("rolled_back"):
                            continue
                        other_preds = other_entry.get("predecessors")
                        other_snaps = other_entry.get("snapshots")
                        if isinstance(other_preds, dict) and other_preds.get(ds_id) == receipt_key:
                            if isinstance(other_snaps, dict):
                                other_snaps[ds_id] = snap
                            other_preds[ds_id] = pred_key
                skipped_ds.append(ds_id)
        entry["rolled_back"] = True
        entry["rolled_back_datasets"] = list(rolled_back_ds)
        entry["skipped_datasets"] = list(skipped_ds)
        entry["snapshots"] = None
        _prune_staged_receipts_locked(root, receipts)
    return {
        "results": {},
        "rolled_back": bool(rolled_back_ds),
        "already_rolled_back": False,
        "rolled_back_datasets": sorted(rolled_back_ds),
        "skipped_datasets": sorted(skipped_ds),
        "unknown": False,
        "clean": True,
    }


def _commit_staged_cluster_fits(state, staged_ids: list[str], *, label_map: Optional[dict[int, int]] = None) -> dict:
    """Atomically validate all original dataset tokens across every staged fit under state_lock and commit them.
    Records post-commit dataset tokens, predecessor ownership, and pre-commit snapshots in the receipt so
    retries, late receipt checks, overlapping rollbacks, and eviction stay strictly consistent.
    Optional ``label_map`` applies a preview-refinement cluster permutation atomically inside the
    commit transaction so server and client cluster numbers stay identical (Round 36 H2)."""
    from collections import OrderedDict
    import inspect
    from services.analysis_query import notebook_filter_lock, notebook_read_filters
    from services.background_work import checkpoint
    from services.genome_loading import state_lock
    if not staged_ids:
        return {"results": {}, "committed": False}
    norm_label_map: Optional[dict[int, int]] = None
    if label_map:
        norm_label_map = {int(k): int(v) for k, v in label_map.items()}
        if any(k < 0 or v < 0 for k, v in norm_label_map.items()) or len(set(norm_label_map.values())) != len(norm_label_map):
            raise ValueError("commit_label_map must be a bijection on non-negative cluster IDs")
    root = _staged_fits_root(state)
    receipt_key = tuple(staged_ids)
    with state_lock(root), notebook_filter_lock():
        receipts = root.__dict__.setdefault("_committed_staged_fit_receipts", OrderedDict())
        if receipt_key in receipts:
            receipts.move_to_end(receipt_key)
            existing_entry = receipts[receipt_key]
            stored_map = existing_entry.get("label_map") if isinstance(existing_entry, dict) else None
            req_map = dict(norm_label_map) if norm_label_map else None
            if req_map != stored_map:
                return {
                    "results": {}, "committed": False, "still_current": False, "superseded": False,
                    "partially_current": False, "label_map_mismatch": True,
                }
            return _check_staged_commit_receipt_locked(root, staged_ids)
        checkpoint()  # Abort cleanly if client disconnected / cancelled before consuming handles.
        _expire_staged_cluster_runs_locked(root)
        runs = root.__dict__.get("_staged_cluster_runs")
        if not runs:
            return {"results": {}, "committed": False}
        located: list[tuple[str, str, dict]] = []
        affected_ds_ids: list[str] = []
        pre_tokens: dict[str, str] = {}
        for sid in staged_ids:
            found = None
            for rkey, rbucket in runs.items():
                if sid in rbucket:
                    found = (rkey, sid, rbucket[sid])
                    break
            if found is None:
                return {"results": {}, "committed": False}
            located.append(found)
        # Validate commit_label_map injectivity across EVERY cluster label present in each staged
        # fit (including unmapped labels that stay fixed) BEFORE consuming handles or mutating
        # state so partial maps can never silently merge distinct clusters (Round 37 M1).
        if norm_label_map:
            for _rkey, _sid, entry in located:
                present = set(entry.get("present_labels") or ()) | set(norm_label_map.keys())
                mapped = [norm_label_map.get(c, c) for c in present]
                if len(set(mapped)) != len(present):
                    raise ValueError("commit_label_map merges distinct clusters")
        # Validate every dataset token AND notebook-filter digest against ONE atomic snapshot
        # across every round BEFORE applying any fit so multi-dataset staged commits can never
        # pass against mutually inconsistent notebook filter states (Round 35 H1 / Round 38 H1).
        commit_nb_snapshot = notebook_read_filters()
        for _rkey, _sid, entry in located:
            nb_map = entry.get("notebook_digests") or {}
            for ds_id, expected_token in entry["tokens"].items():
                base_expected = _strip_notebook_from_token(expected_token)
                expected_nb = nb_map.get(ds_id, _token_notebook_part(expected_token))
                if _dataset_publish_token(root, ds_id) != base_expected:
                    return {"results": {}, "committed": False}
                if _notebook_filter_digest(ds_id, nb_filters=commit_nb_snapshot) != expected_nb:
                    return {"results": {}, "committed": False}
                if ds_id not in affected_ds_ids:
                    affected_ds_ids.append(ds_id)
                    pre_tokens[ds_id] = base_expected
        active_owners = root.__dict__.setdefault("_staged_active_receipt_owner", {})
        candidate_snapshots = {}
        for ds_id in affected_ds_ids:
            ds = root.get_dataset(ds_id)
            if ds is not None:
                candidate_snapshots[ds_id] = _snapshot_dataset_cluster_state(ds)
        run_times = root.__dict__.get("_staged_cluster_run_times") or {}
        for rkey, sid, _entry in located:
            rbucket = runs.get(rkey)
            if rbucket is not None:
                rbucket.pop(sid, None)
                if not rbucket:
                    runs.pop(rkey, None)
                    run_times.pop(rkey, None)
        for _rkey, _sid, entry in located:
            apply_fn = entry["apply"]
            if norm_label_map and len(inspect.signature(apply_fn).parameters) >= 1:
                apply_fn(norm_label_map)
            else:
                apply_fn()
        # Separate validated datasets from actually mutated datasets (Round 26 H2):
        # copy-panel fits validate the underlying dataset token without mutating it, so they
        # must NEVER record a snapshot or take predecessor ownership on an unmutated dataset.
        mutated_ds_ids = [
            ds_id for ds_id in affected_ds_ids
            if _dataset_publish_token(root, ds_id) != pre_tokens.get(ds_id)
        ]
        snapshots = {}
        predecessors: dict[str, Optional[tuple[str, ...]]] = {}
        post_tokens = {}
        for ds_id in mutated_ds_ids:
            if ds_id in candidate_snapshots:
                snapshots[ds_id] = candidate_snapshots[ds_id]
            owner_key, owner_tok = active_owners.get(ds_id, (None, None))
            if (
                owner_key
                and owner_tok == pre_tokens.get(ds_id)
                and owner_key in receipts
                and isinstance(receipts[owner_key], dict)
                and not receipts[owner_key].get("rolled_back")
                and not receipts[owner_key].get("finalized")
            ):
                predecessors[ds_id] = owner_key
            else:
                predecessors[ds_id] = None
            ptok = _dataset_publish_token(root, ds_id)
            post_tokens[ds_id] = ptok
            active_owners[ds_id] = (receipt_key, ptok)
        receipts[receipt_key] = {
            "post_tokens": post_tokens,
            "validated_tokens": {ds_id: _dataset_publish_token(root, ds_id) for ds_id in affected_ds_ids},
            "snapshots": snapshots,
            "predecessors": predecessors,
            "rolled_back": False,
            "finalized": False,
            "label_map": dict(norm_label_map) if norm_label_map else None,
        }
        receipts.move_to_end(receipt_key)
        _prune_staged_receipts_locked(root, receipts)
    return {"results": {}, "committed": True, "still_current": True, "superseded": False, "partially_current": False}


def _clear_dataset_cluster_fit(
    dataset,
    *,
    fit_id: Optional[str] = None,
    peak_regions: Optional[list] = None,
) -> None:
    """Clear a dataset's cluster assignments and invalidate stale staged-commit tokens."""
    dataset.cluster_assignments = {}
    dataset.cluster_fit_id = fit_id
    dataset.cluster_fit_revision = int(getattr(dataset, "cluster_fit_revision", 0) or 0) + 1
    if hasattr(dataset, "sorted_indices"):
        dataset.sorted_indices = None
    for field in ("cluster_element_info", "cluster_feature_settings", "cluster_preparation_sampling", "cluster_refill_added", "cluster_refill_meta", "cluster_model"):
        if hasattr(dataset, field):
            setattr(dataset, field, None)
    if hasattr(dataset, "cluster_is_preview"):
        dataset.cluster_is_preview = False
    if hasattr(dataset, "cluster_fit_sampled"):
        dataset.cluster_fit_sampled = False
    if hasattr(dataset, "cluster_peak_regions"):
        dataset.cluster_peak_regions = peak_regions


def _publish_empty_fit(
    state, req, viewports, dataset_ids, *,
    publish: bool = True,
    initial_tokens: Optional[dict] = None,
    preparation_samples: Optional[dict] = None,
    start_gen: Optional[int] = None,
    expected_datasets: Optional[dict] = None,
) -> tuple[dict, Optional[str], bool]:
    from services.background_work import checkpoint
    from services.genome_loading import state_lock
    from services.workspace_generation import check_expected_generation
    checkpoint()  # A cancelled fit must not replace the workspace's clustering (Codex round 4 #15).
    keys = list(viewports) if viewports else list(dataset_ids)
    fit_id = getattr(req, "label_space", None) or uuid.uuid4().hex
    prep_samples = preparation_samples or {}

    def apply_empty():
        for key in keys:
            view = viewports.get(key) if viewports else None
            ds_id = getattr(view, "dataset_id", key) if view is not None else key
            dataset = state.get_dataset(ds_id) if key == ds_id else None
            if dataset is not None and (expected_datasets is None or expected_datasets.get(ds_id) is dataset):
                _clear_dataset_cluster_fit(dataset, fit_id=fit_id, peak_regions=[])
                if key in prep_samples:
                    dataset.cluster_preparation_sampling = {**prep_samples[key], "used": 0}

    if publish:
        root = _staged_fits_root(state)
        with state_lock(root):
            checkpoint()
            if start_gen is not None:
                check_expected_generation(state, start_gen, context="Empty cluster fit")
            if initial_tokens and any(
                _dataset_scope_publish_token(root, ds_id) != expected_tok
                for ds_id, expected_tok in initial_tokens.items()
            ):
                return {}, None, True
            apply_empty()
        return empty_cluster_all_results(keys), None, False
    staged_id = _stage_cluster_fit(state, initial_tokens or {}, apply_empty, run_id=getattr(req, "staged_run_id", None))
    return empty_cluster_all_results(keys), staged_id, False

@scoped_analysis
def run_cluster_all_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
) -> Dict[str, Any]:
    """Run the shared `/api/cluster_all` endpoint implementation."""
    # Dispatch lifecycle operations by explicit field presence (`is not None` or in `model_fields_set`),
    # NEVER truthiness, so empty lists or explicit nulls cannot fall through into `_publish_empty_fit`
    # and wipe published fits (Round 33 H1 / Round 34 H1).
    fields_set = set(getattr(req, "model_fields_set", ()))
    raw_finalize = getattr(req, "finalize_staged_fits", None)
    if raw_finalize is not None or "finalize_staged_fits" in fields_set:
        finalize_ids = [str(cid) for cid in (raw_finalize or ()) if cid]
        if not finalize_ids:
            return {"results": {}, "finalized": False}
        return _finalize_staged_cluster_fits(state, finalize_ids)
    raw_rollback = getattr(req, "rollback_staged_fits", None)
    if raw_rollback is not None or "rollback_staged_fits" in fields_set:
        rollback_ids = [str(cid) for cid in (raw_rollback or ()) if cid]
        if not rollback_ids:
            return {"results": {}, "rolled_back": False, "revoked": False, "resolved": False}
        return _rollback_staged_cluster_fits(state, rollback_ids)
    raw_check = getattr(req, "check_staged_commit_receipts", None)
    if raw_check is not None or "check_staged_commit_receipts" in fields_set:
        check_receipt_ids = [str(cid) for cid in (raw_check or ()) if cid]
        if not check_receipt_ids:
            return {
                "results": {}, "committed": False, "still_current": False, "superseded": False,
                "partially_current": False, "rolled_back": False, "revoked": False,
                "finalized": False, "found": False, "never_committed": True,
            }
        return _check_staged_commit_receipt(state, check_receipt_ids)
    raw_commit_list = getattr(req, "commit_staged_fits", None)
    raw_commit_one = getattr(req, "commit_staged_fit", None)
    if (
        raw_commit_list is not None
        or raw_commit_one is not None
        or "commit_staged_fits" in fields_set
        or "commit_staged_fit" in fields_set
    ):
        commit_ids = [str(cid) for cid in (raw_commit_list or ()) if cid]
        if raw_commit_one and str(raw_commit_one) not in commit_ids:
            commit_ids.append(str(raw_commit_one))
        if not commit_ids:
            return {"results": {}, "committed": False}
        return _commit_staged_cluster_fits(state, commit_ids, label_map=getattr(req, "commit_label_map", None))
    if getattr(req, "commit_label_map", None) is not None or "commit_label_map" in fields_set:
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="commit_label_map requires commit_staged_fit or non-empty commit_staged_fits")
    timings = EndpointTimings()
    t0 = timings.started_at
    publish = getattr(req, "publish", True) is not False
    if (getattr(req, "staged_run_id", None) is not None or "staged_run_id" in fields_set) and publish:
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="staged_run_id requires publish=False")

    from services.cluster_assignment import check_cluster_method
    check_cluster_method(req.method)  # before any reads are loaded
    pre_targets = _PRE_QUEUE_RESOLVED_TARGETS.get()
    dataset_ids = list(pre_targets) if pre_targets is not None else resolve_dataset_ids(state, dataset_ids=req.dataset_ids)
    # Validate pre-queue dataset identities AND capture an atomic notebook-filter snapshot BEFORE
    # capability/peak/scoring work so queued or mid-flight notebook ABA toggles can never decouple
    # scoring from publish-token validation (Round 31 H3+H5 / Round 37 H1).
    initial_tokens, stale_pre_queue, nb_snapshot = _capture_initial_publish_tokens(
        state, dataset_ids, check_pre_queue=True, return_notebook_filters=True,
    )
    if stale_pre_queue:
        return timings.attach({"results": {}, "published": False, "stale": True})
    from services.lift.capability import require_for_ids
    require_for_ids(state, dataset_ids, "clustering")  # live-lift datasets: P2b
    log_clustering_diagnostic(
        f"Clustering: method={req.method}, k={req.k}, peaks={len(req.peak_regions)}, datasets={dataset_ids}"
    )
    log_clustering_diagnostic(
        f"  Thresholds: subnucleosomal={req.subnucleosomal_threshold}bp, "
        f"accessibility={req.accessibility_threshold}"
    )
    sample_seed = normalize_sample_seed(req.sample_seed)
    cluster_random_state = random_state_from_seed(sample_seed, "cluster_all", req.method)

    chrom = state.translate_chrom(chrom)
    if not dataset_ids:
        return timings.attach({"results": {}})

    from services.server_activity import maybe_test_delay, track_activity
    req_views = getattr(req, "viewports", None) or []
    panel_keys = [v.result_key for v in req_views if getattr(v, "result_key", None)] or None
    panel_count = len(panel_keys) if panel_keys else len(dataset_ids)
    cluster_label = f"Clustering {panel_count} panels…" if panel_count > 1 else "Clustering…"
    with track_activity("cluster_fit", cluster_label, state=state, datasets=dataset_ids, panels=panel_keys, phase="preparing") as _cluster_act:
        maybe_test_delay("cluster_fit", _cluster_act, steps=4, total=4, unit="steps",
                         phases=("fit 1/4", "fit 2/4", "fit 3/4", "fit 4/4"))
        return _run_cluster_all_tracked(
            state=state, req=req, chrom=chrom, start=start, end=end, spanning=spanning,
            timings=timings, t0=t0, dataset_ids=dataset_ids, sample_seed=sample_seed,
            cluster_random_state=cluster_random_state, activity=_cluster_act,
            publish=publish, initial_tokens=initial_tokens, nb_snapshot=nb_snapshot,
        )


def _run_cluster_all_tracked(
    *, state, req, chrom, start, end, spanning, timings, t0, dataset_ids,
    sample_seed, cluster_random_state, activity, publish=True, initial_tokens=None,
    nb_snapshot=None,
) -> Dict[str, Any]:
    from services.genome_loading import state_lock
    from services.workspace_generation import check_expected_generation
    start_gen = _start_cluster_generation(state)
    expected_datasets = {did: state.get_dataset(did) for did in dataset_ids}
    # Validate viewports and extra_chroms BEFORE checking empty peaks so invalid viewport
    # requests ALWAYS return HTTP 400 and never erase valid fits (Round 29 H4 + M12).
    req_viewports_list = list(getattr(req, 'viewports', None) or [])
    validated_viewports: dict = {}
    if req_viewports_list:
        validated_viewports = {view.result_key: view for view in req_viewports_list}
        if len(validated_viewports) != len(req_viewports_list):
            raise ValueError('Duplicate clustering window keys')
        no_peaks_given = (
            not getattr(req, 'peak_regions', None)
            and not any(getattr(v, 'peak_regions', None) for v in req_viewports_list)
            and not getattr(state, 'peak_regions', None)
        )
        for view in list(validated_viewports.values()):
            if view.end <= view.start:
                raise ValueError('Invalid clustering window')
            if view.dataset_id not in dataset_ids:
                if no_peaks_given:
                    validated_viewports.pop(view.result_key, None)
                    continue
                raise ValueError('Invalid clustering window')
            if view.result_key != view.dataset_id and (
                view.result_key in dataset_ids or state.get_dataset(view.result_key) is not None
            ):
                raise ValueError('Invalid clustering window')
    elif getattr(req, 'extra_chroms', None):
        extra_jobs = build_cluster_jobs(chrom, dataset_ids, req.extra_chroms, state)
        seen_rkeys: set[str] = set()
        for _jc, ds_id, rk in extra_jobs:
            if rk in seen_rkeys:
                raise ValueError(f"Duplicate clustering job key '{rk}'")
            seen_rkeys.add(rk)
            if rk != ds_id and (rk in dataset_ids or state.get_dataset(rk) is not None):
                raise ValueError(f"Extra-chromosome result key '{rk}' collides with an existing dataset")

    phase_start = time.perf_counter()
    # Resolve every window's active peaks and validate cross-window peak width compatibility
    # BEFORE checking empty peaks so disabled-first window ordering never bypasses validation
    # and never erases valid fits (Round 30 M4).
    pre_window_peaks: dict = {}
    for key, view in validated_viewports.items():
        if view.peak_regions:
            w_peaks, w_modes = active_peak_regions(view.peak_regions, view.start)
            if req.method in ("binary", "combinatorial") and "tf" in w_modes:
                w_modes = ["accessibility" if m == "tf" else m for m in w_modes]
            pre_window_peaks[key] = (w_peaks, w_modes)
    if pre_window_peaks and not req.peak_regions:
        # Windows with their own peaks and no shared list: use the first window with active peaks
        # (or the first window if all are disabled) as reference, then validate every window against it.
        first_active = next((pm for pm in pre_window_peaks.values() if pm[0]), None)
        peaks, peak_modes = first_active if first_active is not None else next(iter(pre_window_peaks.values()))
    else:
        peaks, peak_modes = active_cluster_peaks(req, state, start, chrom, end)
    expected_widths = [p[1] - p[0] for p in peaks]
    for own, _modes in pre_window_peaks.values():
        if [p[1] - p[0] for p in own] != expected_widths:
            raise ValueError('Each window needs the same number of peaks, matched in width')
    timings.add("parse_peaks", phase_start)

    if not peaks:
        # No active peak: a fit of nothing, published as one (Codex round 4 #15).
        empty_res, staged_id, stale = _publish_empty_fit(
            state, req, validated_viewports, dataset_ids,
            publish=publish, initial_tokens=initial_tokens,
            start_gen=start_gen, expected_datasets=expected_datasets,
        )
        if stale:
            return timings.attach({"results": {}, "published": False, "stale": True})
        return timings.attach({"results": empty_res, **({"staged_fit_id": staged_id} if staged_id else {})})

    use_compact_path = any(mode != "off" for mode in peak_modes)
    all_window_modes = list(peak_modes)
    for view in (getattr(req, 'viewports', None) or []):
        if getattr(view, 'peak_regions', None):
            all_window_modes.extend(active_peak_regions(view.peak_regions, view.start)[1])
    include_methylation = cluster_modes_need_methylation(all_window_modes)
    # A one-strand window needs deamination marks to tell reads' strands.
    if any(getattr(view, 'strand', None) for view in (getattr(req, 'viewports', None) or [])):
        include_methylation = True
    include_layers = cluster_modes_need_layers(all_window_modes)
    include_layer_qualities = cluster_modes_need_layer_qualities(all_window_modes, req.cluster_feature_rules)
    norm_req_read_ids = _normalize_prequeue_ds_map(state, getattr(req, "read_ids", None))
    norm_req_exclude_ids = _normalize_prequeue_ds_map(state, getattr(req, "exclude_read_ids", None))
    norm_req_lift_hap = _normalize_prequeue_str_map(state, getattr(req, "lift_hap_by_dataset", None))
    analysis_query = AnalysisReadQuery.from_request(
        state,
        capability="clustering",
        lift_hap_by_dataset=norm_req_lift_hap,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_ids=dataset_ids,
        read_ids_by_dataset=None if getattr(req,'viewports',None) else norm_req_read_ids,
        exclude_read_ids_by_dataset=norm_req_exclude_ids,
        notebook_scope=True,
        notebook_filters_override=nb_snapshot,
        max_reads=req.max_reads,
        sample_seed=sample_seed,
        include_methylation=include_methylation,
        include_layers=include_layers,
        requested_layers=cluster_modes_requested_layers(all_window_modes),
        include_layer_qualities=include_layer_qualities,
    )
    chrom = analysis_query.chrom
    dataset_ids = analysis_query.dataset_ids
    sample_seed = analysis_query.sample_seed
    cluster_rule_context = build_cluster_rule_context(state, chrom, start, end)

    from services.columnar_clustering import ColumnarPatterns, use_columnar_clustering
    from services.packed_reads import bounded_read_analysis
    from contextlib import nullcontext
    columnar = (ColumnarPatterns(peaks, start, peak_modes=peak_modes,
                                subnucleosomal_threshold=req.subnucleosomal_threshold,
                                accessibility_threshold=req.accessibility_threshold,
                                cluster_feature_rules=req.cluster_feature_rules,
                                cluster_rule_context=cluster_rule_context)
                if use_compact_path and use_columnar_clustering(state, req, analysis_query) else None)

    all_reads = []
    all_compact = []
    dataset_read_ids = {}
    dataset_read_stats = {}
    working_totals = {}
    preparation_samples = {}
    capped_by_max_reads = set()
    cohort_descriptions = {}
    joint_report = {}

    def with_performance_sampling(payload, *, update_state: bool = False):
        if joint_report:
            payload["joint_cohort"] = joint_report
        for key, desc in cohort_descriptions.items():
            if key in payload.get("results", {}):
                payload["results"][key]["cohort"] = desc
        for key, result in payload.get('results', {}).items():
            if key in preparation_samples:
                result['preparation_sampling'] = {
                    **preparation_samples[key], 'used': len(result.get('assignments', {})),
                }
            if key in capped_by_max_reads:
                result['analysis_capped'] = True
            if update_state and publish:
                view = viewports.get(key) if viewports else None
                own_ds_id = (view.dataset_id if view is not None else key)
                dataset = state.get_dataset(own_ds_id) if (key == own_ds_id and key in dataset_ids) else None
                if dataset is not None and expected_datasets.get(own_ds_id) is dataset:
                    dataset.cluster_preparation_sampling = result.get('preparation_sampling')
                    dataset.cluster_is_preview = bool(getattr(req, 'is_preview', False))
                    prep_info = result.get('preparation_sampling')
                    prep_sampled = bool(
                        isinstance(prep_info, dict)
                        and (
                            prep_info.get('method') == 'displayed_reads_v1'
                            or int(prep_info.get('total_alignments') or 0) > int(prep_info.get('selected_names') or 0)
                        )
                    )
                    dataset.cluster_fit_sampled = bool(prep_sampled or (key in capped_by_max_reads))
        if getattr(state, 'performance', {}).get('effective') == 'low':
            for key, result in payload.get('results', {}).items():
                result['performance_sampling'] = {
                    'used': len(result.get('assignments', {})),
                    'total': working_totals.get(key, 0),
                }
        return payload

    t1 = time.perf_counter()

    phase_start = time.perf_counter()
    viewports = {view.result_key: view for view in (getattr(req, 'viewports', None) or [])}
    if viewports:
        if len(viewports) != len(req.viewports):
            raise ValueError('Duplicate clustering window keys')
        for view in viewports.values():
            if view.dataset_id not in dataset_ids or view.end <= view.start:
                raise ValueError('Invalid clustering window')
            # Reject a copy/aliased viewport whose result_key collides with another registered
            # dataset so dataset e can never overwrite dataset d's stored clustering (Round 28 H3).
            if view.result_key != view.dataset_id and (
                view.result_key in dataset_ids or state.get_dataset(view.result_key) is not None
            ):
                raise ValueError('Invalid clustering window')
        chrom_jobs = [(state.translate_chrom(view.chrom), view.dataset_id, view.result_key) for view in viewports.values()]
        window_peaks = dict(pre_window_peaks)
        for own, _modes in window_peaks.values():
            if [p[1] - p[0] for p in own] != [p[1] - p[0] for p in peaks]:
                raise ValueError('Each window needs the same number of peaks, matched in width')
        # Each window's features are read at its own peaks, modes, start and genomic
        # context (the shared peaks are offsets, so a window without its own
        # uses them from its start; Round 30 M7 preserves per-window peak_modes during fitting).
        window_groups = {
            key: (
                window_peaks[key][0] if key in window_peaks else peaks,
                view.start,
                build_cluster_rule_context(state, state.translate_chrom(view.chrom), view.start, view.end),
                None,
                window_peaks[key][1] if key in window_peaks else peak_modes,
            )
            for key, view in viewports.items()
        }
    else:
        chrom_jobs = build_cluster_jobs(chrom, dataset_ids, req.extra_chroms, state)
        window_peaks = {}
        window_groups = None
    timings.add("build_jobs", phase_start)

    for _job_idx, (job_chrom, dataset_id, result_key) in enumerate(chrom_jobs):
        activity.update(
            phase=f"loading panel {_job_idx + 1}/{len(chrom_jobs)}" if len(chrom_jobs) > 1 else "loading reads",
            done=_job_idx,
            total=len(chrom_jobs),
            unit="panels",
        )
        phase_start = time.perf_counter()
        view = viewports.get(result_key)
        view_union_scopes = getattr(view, "union_scopes", None) if view is not None else None
        view_filter_groups = getattr(view, "filter_groups", None) if view is not None else None
        # Whenever a viewport runs while a server-side notebook read filter is active on this dataset,
        # fold the raw unexpanded notebook filter as an independent conjunctive group (evaluated with
        # single-level non-sibling ordinary matching) so explicit viewport IDs can never bypass the
        # notebook restriction and ordinary IDs never cross-match siblings (Round 33 M6 / Round 34 H5).
        ignore_query_read_ids = False
        if view is not None:
            nb_ids = analysis_query.notebook_read_ids_for_dataset(dataset_id)
            if nb_ids is not None:
                view_filter_groups = [*(view_filter_groups or ()), [str(raw) for raw in nb_ids if raw]]
                ignore_query_read_ids = True
            # Preserve dataset-level req.read_ids alongside viewports (resolving aliases such as
            # 'primary' against pre-queue admission bindings when queued) so adding viewports never
            # silently drops a top-level dataset restriction (Round 38 M1 / Round 39 M1 / Round 41 H10).
            ds_req_rids = (norm_req_read_ids or {}).get(dataset_id)
            if ds_req_rids is not None:
                view_filter_groups = [*(view_filter_groups or ()), [str(raw) for raw in ds_req_rids if raw]]
                ignore_query_read_ids = True
        from services.read_selection import (
            compile_filter_groups,
            compile_scope_predicate,
            read_matches_compiled_groups,
            read_matches_compiled_scope,
            validate_scope_dict,
        )
        compiled_view_groups = compile_filter_groups(view_filter_groups) if view_filter_groups is not None else None
        if view is not None:
            _excl_inline = list(getattr(view, 'exclude_read_ids', None) or ())
            _excl_by_view = list((getattr(req, 'exclude_read_ids_by_view', None) or {}).get(result_key) or ())
            _excl_by_ds = list((getattr(analysis_query, 'exclude_read_ids_by_dataset', None) or {}).get(dataset_id) or ())
            hidden_here_job = list(dict.fromkeys([*_excl_inline, *_excl_by_view, *_excl_by_ds])) or None
        else:
            hidden_here_job = (getattr(analysis_query, 'exclude_read_ids_by_dataset', None) or {}).get(dataset_id)
        hidden_drop_job = with_graph_record_keys(list(hidden_here_job)) if hidden_here_job else None
        view_structured_scope = None
        compiled_view_structured = None
        if view is not None and view_union_scopes is not None:
            view_structured_scope = validate_scope_dict({
                "union_scopes": view_union_scopes,
                "read_ids": view.read_ids,
                "exact_read_ids": bool(getattr(view, "exact_read_ids", False)),
                "filter_groups": view_filter_groups,
                "exclude_read_ids": list(hidden_here_job) if hidden_here_job else None,
            })
            compiled_view_structured = compile_scope_predicate(view_structured_scope)
            ignore_query_read_ids = True
        from services.cluster_sample import prepare_cluster_sample, using_cluster_sample
        sample = None if (view_filter_groups is not None or view_structured_scope is not None) else prepare_cluster_sample(state, dataset_id, job_chrom,
            view.start if view else start, view.end if view else end,
            req.preparation_sample_count, sample_seed,
            read_ids=view.read_ids if view else analysis_query.read_ids_for_dataset(dataset_id),
            exclude_ids=hidden_here_job,
            strand=getattr(view, 'strand', None) if view else None)
        timings.add('sample_selection', phase_start)
        phase_start = time.perf_counter()
        from services.working_sets import (
            excluding_read_ids,
            preserving_conjunctive_filter_groups,
            preserving_structured_read_scope,
        )
        with (
            using_cluster_sample(sample),
            excluding_read_ids(hidden_drop_job),
            preserving_structured_read_scope(view_structured_scope) if view_structured_scope is not None else (
                preserving_conjunctive_filter_groups(view_filter_groups) if view_filter_groups is not None else nullcontext()
            ),
            bounded_read_analysis() if columnar is not None else nullcontext(),
        ):
            working_set = analysis_query.build_working_set(
                state,
                dataset_id,
                chrom=job_chrom,
                **(dict(
                    start=view.start,
                    end=view.end,
                    read_ids=None if view_structured_scope is not None else view.read_ids,
                    exact_read_ids=False if view_structured_scope is not None else bool(getattr(view, "exact_read_ids", False)),
                    allow_sampled_cache=bool(getattr(view, "exact_read_ids", False)) and view_filter_groups is None and view_structured_scope is None,
                    lift_hap=view.lift_hap,
                    strand=view.strand,
                    ignore_query_read_ids=ignore_query_read_ids,
                ) if view else dict(allow_sampled_cache=False)),
                **(dict(broad_prefetch_multiplier=3) if sample is not None else {}),
            )
        timings.add("working_set", phase_start)
        if sample is not None:
            preparation_samples[result_key] = dict(target_names=sample.target,
                selected_names=len(sample.names), total_alignments=sample.total,
                prepared_reads=len(working_set.reads), fingerprint=sample.fingerprint,
                sample_seed=sample_seed, method='bottom_k_qname_v1', chrom=job_chrom,
                result_key=result_key, dataset_id=dataset_id,
                start=view.start if view else start, end=view.end if view else end)
        working_totals[result_key] = working_set.total_overlapping
        if getattr(working_set, "lift_cohort", None):
            cohort_descriptions[result_key] = working_set.lift_cohort

        if not working_set.reads:
            dataset_read_ids[result_key] = []
            continue

        if columnar is not None:
            # No expanded cohort list or full positional feature matrix is
            # retained. Apply the identical native coverage rule per molecule.
            from services.read_metrics import read_covers_regions
            phase_start = time.perf_counter()
            original_ids = []
            for read in working_set.reads:
                if compiled_view_structured is not None and not read_matches_compiled_scope(read, compiled_view_structured):
                    continue
                if compiled_view_structured is None and compiled_view_groups is not None and not read_matches_compiled_groups(read, compiled_view_groups):
                    continue
                if not read_covers_regions(read, peaks):
                    continue
                original_ids.append(read['id'])
                columnar.append(prefix_compact_read({**read, '_consensus_dataset_id': dataset_id,
                    '_consensus_chrom': job_chrom, '_cluster_group': result_key}, result_key))
            dataset_read_ids[result_key] = original_ids
            dataset_read_stats[result_key] = {
                'eligible_read_count': len(working_set.reads),
                'peak_covering_read_count': len(original_ids),
                'analysis_read_count': len(original_ids),
            }
            timings.add('columnar_features', phase_start)
            continue

        reads_for_job = (working_set.reads if view else analysis_query.filter_reads_for_dataset(dataset_id, working_set.reads))
        if compiled_view_structured is not None:
            reads_for_job = [read for read in reads_for_job if read_matches_compiled_scope(read, compiled_view_structured)]
        else:
            if compiled_view_groups is not None:
                reads_for_job = [read for read in reads_for_job if read_matches_compiled_groups(read, compiled_view_groups)]
            if view and view.read_ids is not None:
                if getattr(view, "exact_read_ids", False):
                    from services.read_selection import read_id_keys
                    exact_allowed = set(with_graph_record_keys(view.read_ids))
                    reads_for_job = [
                        read for read in reads_for_job
                        if bool(read_id_keys(read) & exact_allowed)
                    ]
                else:
                    from services.read_selection import filter_reads_by_ordinary_id_set
                    reads_for_job = filter_reads_by_ordinary_id_set(reads_for_job, set(with_graph_record_keys(view.read_ids)))
            if view:
                hidden_here = (getattr(req, 'exclude_read_ids_by_view', None) or {}).get(result_key)
                if hidden_here:
                    drop = with_graph_record_keys(list(hidden_here))
                    reads_for_job = [read for read in reads_for_job if not read_matches_id_filter(read, drop)]
        if view and getattr(view, 'strand', None):
            from services.read_strand import filter_reads_by_strand, strand_calls
            reads_for_job = filter_reads_by_strand(reads_for_job, view.strand, strand_calls(state, dataset_id))
        if reads_for_job is not working_set.reads and len(reads_for_job) != len(working_set.reads):
            phase_start = time.perf_counter()
            log_clustering_diagnostic(
                f"  {result_key}: {len(reads_for_job)}/{len(working_set.reads)} reads from req.read_ids"
            )
            timings.add("read_id_filter", phase_start)

        phase_start = time.perf_counter()
        eligible_count = len(reads_for_job)
        job_peaks = window_peaks[result_key][0] if result_key in window_peaks else peaks
        reads_for_job = filter_reads_covering_regions(reads_for_job, job_peaks)
        peak_covering_count = len(reads_for_job)
        timings.add("peak_cover_filter", phase_start)
        if peak_covering_count != eligible_count:
            log_clustering_diagnostic(
                f"  {result_key}: peak coverage filter "
                f"{eligible_count} -> {peak_covering_count} reads"
            )

        if not reads_for_job:
            dataset_read_ids[result_key] = []
            dataset_read_stats[result_key] = {
                "eligible_read_count": eligible_count,
                "peak_covering_read_count": 0,
                "analysis_read_count": 0,
            }
            continue

        if analysis_query.max_reads and len(reads_for_job) > analysis_query.max_reads:
            phase_start = time.perf_counter()
            pre_sample_count = len(reads_for_job)
            capped_by_max_reads.add(result_key)
            reads_for_job = analysis_query.cap_reads(
                reads_for_job,
                namespace="cluster_all",
                label=result_key,
            )
            log_clustering_diagnostic(
                f"  {result_key}: stable analysis read cap "
                f"{pre_sample_count} -> {len(reads_for_job)} reads"
            )
            timings.add("analysis_sampling", phase_start)

        if use_compact_path:
            phase_start = time.perf_counter()
            original_ids = []
            prefixed_reads = []
            for read in reads_for_job:
                original_ids.append(cohort_read_id(read))
                prefixed_reads.append(prefix_compact_read({**read, '_consensus_dataset_id': dataset_id,
                    '_consensus_chrom': job_chrom, '_cluster_group': result_key}, result_key))
            all_compact.extend(prefixed_reads)
            timings.add("compact_prep", phase_start)
            log_clustering_diagnostic(
                f"  {result_key}: using working set ({len(reads_for_job)} compact reads)"
            )
        else:
            phase_start = time.perf_counter()
            reads_df = compact_reads_to_dataframe(reads_for_job, start, end)
            timings.add("dataframe_prep", phase_start)
            log_clustering_diagnostic(f"  {result_key}: using working set ({len(reads_df)} reads)")

            if reads_df.empty:
                dataset_read_ids[result_key] = []
                continue

            reads_df = reads_df.copy()
            original_ids = (
                reads_df["read_id"].tolist()
                if "read_id" in reads_df.columns
                else [str(index) for index in range(len(reads_df))]
            )
            from services.clustering_inputs import encode_prefixed_read_id
            reads_df["read_id"] = [encode_prefixed_read_id(result_key, read_id) for read_id in original_ids]
            reads_df["_dataset_id"] = result_key
            reads_df["_original_id"] = original_ids
            all_reads.append(reads_df)

        dataset_read_ids[result_key] = original_ids
        dataset_read_stats[result_key] = {
            "eligible_read_count": eligible_count,
            "peak_covering_read_count": peak_covering_count,
            "analysis_read_count": len(original_ids),
        }

    if all_compact:
        from services.lift.joint import prepare_joint_cohort
        all_compact, joint_report = prepare_joint_cohort(state, all_compact, dataset_ids)
        if not any(getattr(state.get_dataset(d), "data_type", None) == "bam_livelift" or
                   getattr(state.get_dataset(d), "molecule_groups", None) for d in dataset_ids):
            joint_report = {}  # native cohorts without declarations retain their existing response
        for key in dataset_read_ids:
            dataset_read_ids[key] = [r["_original_id"] for r in all_compact if r.get("_cluster_group") == key]
            if key in dataset_read_stats:
                dataset_read_stats[key]["analysis_read_count"] = len(dataset_read_ids[key])
    t2 = time.perf_counter()
    total_reads = (len(columnar) if columnar is not None else
                   len(all_compact) if use_compact_path else sum(len(df) for df in all_reads))
    log_clustering_diagnostic(
        f"  Loaded {total_reads} reads from {len(dataset_ids)} datasets in {t2-t1:.2f}s"
    )

    cluster_features = {}
    if columnar is not None:
        if not len(columnar):
            empty_res, staged_id, stale = _publish_empty_fit(
                state, req, viewports, dataset_ids, publish=publish,
                initial_tokens=initial_tokens, preparation_samples=preparation_samples,
                start_gen=start_gen, expected_datasets=expected_datasets,
            )
            if stale:
                return timings.attach({"results": {}, "published": False, "stale": True})
            return timings.attach(with_performance_sampling({"results": empty_res, **({"staged_fit_id": staged_id} if staged_id else {})}))
        activity.update(phase="fit combinatorial", done=None, total=None, unit=None)
        phase_start = time.perf_counter()
        assignments, counts, sorted_idx, element_info = columnar.finish()
        timings.add('cluster_columnar', phase_start)
    elif use_compact_path:
        if not all_compact:
            empty_res, staged_id, stale = _publish_empty_fit(
                state, req, viewports, dataset_ids, publish=publish,
                initial_tokens=initial_tokens, preparation_samples=preparation_samples,
                start_gen=start_gen, expected_datasets=expected_datasets,
            )
            if stale:
                return timings.attach({"results": {}, "published": False, "stale": True})
            return timings.attach(with_performance_sampling({"results": empty_res, **({"staged_fit_id": staged_id} if staged_id else {})}))

        activity.update(phase=f"fit ({req.method})", done=None, total=None, unit=None)
        phase_start = time.perf_counter()
        assignments, counts, sorted_idx, element_info = cluster_compact_reads(
            all_compact,
            peaks,
            start,
            req.k,
            req.method,
            subnucleosomal_threshold=req.subnucleosomal_threshold,
            accessibility_threshold=req.accessibility_threshold,
            peak_modes=peak_modes,
            random_state=cluster_random_state,
            cluster_feature_rules=req.cluster_feature_rules,
            cluster_rule_context=cluster_rule_context,
            window_groups=window_groups,
            resolution=getattr(req, "resolution", 1.0),
            features_out=cluster_features if req.method not in ("binary", "combinatorial") else None,
        )
        timings.add("cluster_compact", phase_start)
    else:
        if not all_reads:
            empty_res, staged_id, stale = _publish_empty_fit(
                state, req, viewports, dataset_ids, publish=publish,
                initial_tokens=initial_tokens, preparation_samples=preparation_samples,
                start_gen=start_gen, expected_datasets=expected_datasets,
            )
            if stale:
                return timings.attach({"results": {}, "published": False, "stale": True})
            return timings.attach(with_performance_sampling({"results": empty_res, **({"staged_fit_id": staged_id} if staged_id else {})}))

        phase_start = time.perf_counter()
        combined_df = pd.concat(all_reads, ignore_index=True)
        timings.add("dataframe_concat", phase_start)

        phase_start = time.perf_counter()
        assignments, counts, sorted_idx, element_info = cluster_reads(
            combined_df,
            peaks,
            req.k,
            start,
            req.method,
            subnucleosomal_threshold=req.subnucleosomal_threshold,
            accessibility_threshold=req.accessibility_threshold,
            peak_modes=peak_modes,
            random_state=cluster_random_state,
            resolution=getattr(req, "resolution", 1.0),
        )
        timings.add("cluster_dataframe", phase_start)

    t3 = time.perf_counter()
    log_clustering_diagnostic(f"  Clustering took {t3-t2:.2f}s, total {t3-t0:.2f}s")

    phase_start = time.perf_counter()
    # The response is built before publishing any workspace clustering.

    response = {
        "sample_seed": sample_seed,
        "cluster_random_state": cluster_random_state,
    }
    if columnar is not None:
        response['analysis_storage'] = columnar.diagnostics()
    if req.method == "graph":
        response["resolution"] = float(req.resolution)
    def _peak_region_payload():
        return [
            {
                "start": start + peak[0],
                "end": start + peak[1],
                "mode": peak_modes[index] if index < len(peak_modes) else "accessibility",
            }
            for index, peak in enumerate(peaks)
        ]

    if element_info and "cluster_patterns" in element_info:
        response["cluster_patterns"] = element_info["cluster_patterns"]
        response["peak_regions"] = _peak_region_payload()
    elif use_compact_path and req.method not in ("binary", "combinatorial") and assignments:
        # Non-combinatorial methods (kmeans, etc.) carry per-cluster centroids so
        # the frontend can dynamically reassign reads to the nearest centroid as
        # the viewport changes. Centroids are global across the jointly-clustered
        # datasets, like cluster_patterns.
        if cluster_features:
            centroids, centroid_peak_widths = compute_cluster_centroids_from_features(
                cluster_features['features'], cluster_features['read_ids'],
                cluster_features['peak_widths'], assignments)
        else:
            centroids, centroid_peak_widths = compute_cluster_centroids_from_compact(
                all_compact,
                peaks,
                start,
                assignments,
                subnucleosomal_threshold=req.subnucleosomal_threshold,
                peak_modes=peak_modes,
                cluster_feature_rules=req.cluster_feature_rules,
                cluster_rule_context=cluster_rule_context,
                window_groups=window_groups,
            )
        if centroids:
            response["cluster_centroids"] = centroids
            response["cluster_peak_widths"] = centroid_peak_widths
            response["peak_regions"] = _peak_region_payload()
    # The feature thresholds the model was fitted with, so a later assignment to it (the notebook's refill) reads
    # each read's features as the fit did (final 3.1.4 audit #10).
    if response.get("cluster_patterns") or response.get("cluster_centroids"):
        response["subnucleosomal_threshold"] = int(req.subnucleosomal_threshold)
        response["accessibility_threshold"] = float(req.accessibility_threshold)
    # The fit's molecule metric cohort, for every fit with a metric column (with or without patterns or centroids):
    # dynamic assignment (Codex C2-1), merges and the map rank a view's reads against the reads the fit ranked, not
    # against the view's own. Kept with the stored feature settings for requests without explicit peaks.
    metric_cohort = _fitted_metric_cohort(columnar, all_compact, all_window_modes, req.cluster_feature_rules)
    if metric_cohort:
        response["cluster_metric_cohort"] = metric_cohort

    # Per-panel clustering matched to a shared reference: this fit's clusters take the reference's numbers.
    label_map = reference_label_map(getattr(req, "reference", None), response.get("cluster_centroids"))
    if label_map:
        assignments = {rid: label_map.get(int(c), int(c)) for rid, c in assignments.items()}
        response["cluster_centroids"] = {label_map.get(int(c), int(c)): v for c, v in response["cluster_centroids"].items()}
        response["matched_label_space"] = req.reference.label_space
        response["label_map"] = {int(a): int(b) for a, b in label_map.items()}
    # Persist centroid-model metadata on element_info so staged commit_label_map relabeling
    # updates stored server centroids alongside assignments (Round 37 M2).
    if response.get("cluster_centroids"):
        if isinstance(element_info, dict):
            element_info = {
                **element_info,
                "cluster_centroids": dict(response["cluster_centroids"]),
                **({"cluster_peak_widths": list(response["cluster_peak_widths"])} if response.get("cluster_peak_widths") else {}),
            }
        else:
            element_info = {
                "method": req.method,
                "cluster_centroids": dict(response["cluster_centroids"]),
                **({"cluster_peak_widths": list(response["cluster_peak_widths"])} if response.get("cluster_peak_widths") else {}),
            }
    from services.background_work import checkpoint
    checkpoint()  # A cancelled fit must not replace the workspace's clustering.
    cluster_model_meta = {
        "chrom": chrom,
        "start": int(start),
        "end": int(end),
        "patterns": response.get("cluster_patterns") or {},
        "centroids": response.get("cluster_centroids") or {},
        "peak_widths": response.get("cluster_peak_widths"),
        "peak_regions": response.get("peak_regions") or _peak_region_payload(),
        "subnucleosomal_threshold": int(req.subnucleosomal_threshold),
        "accessibility_threshold": float(req.accessibility_threshold),
        "feature_rules": req.cluster_feature_rules,
        "metric_cohort": metric_cohort,
    }
    fit_id_resolved = (req.reference.label_space if label_map else getattr(req, "label_space", None)) or uuid.uuid4().hex
    feature_settings_payload = {
        "subnucleosomal_threshold": req.subnucleosomal_threshold,
        "cluster_feature_rules": list(req.cluster_feature_rules or []),
        **({"metric_cohort": metric_cohort} if metric_cohort else {}),
    }
    own_publish_keys = {rk for (_jc, ds_id, rk) in chrom_jobs if rk == ds_id}
    # Record every viewport's effective (peaks, modes, view.start) so shifted windows without
    # explicit peak_regions publish the exact shifted genomic coordinates they fitted (Round 30 M6).
    window_peaks_by_key = (
        {
            key: (
                window_peaks[key][0] if key in window_peaks else peaks,
                window_peaks[key][1] if key in window_peaks else peak_modes,
                view.start,
            )
            for key, view in viewports.items()
        }
        if viewports else None
    )
    if publish:
        from services.analysis_query import notebook_filter_lock, notebook_read_filters
        root = _staged_fits_root(state)
        with state_lock(root), notebook_filter_lock():
            checkpoint()
            check_expected_generation(state, start_gen, context="Cluster fit")
            pub_nb_snapshot = notebook_read_filters()
            # Validate EVERY dataset token AND notebook-filter digest of the joint fit against ONE
            # atomic snapshot under state_lock + notebook_filter_lock BEFORE mutating any dataset
            # (Round 27 H1 / Round 35 H1 / Round 38 H1).
            if initial_tokens and any(
                _dataset_scope_publish_token(root, ds_id, nb_filters=pub_nb_snapshot) != expected_tok
                for ds_id, expected_tok in initial_tokens.items()
            ):
                return timings.attach({"results": {}, "published": False, "stale": True})
            results = assemble_cluster_all_results(
                fit_id=fit_id_resolved,
                assignments=assignments,
                dataset_read_ids=dataset_read_ids,
                cluster_model=cluster_model_meta,
                dataset_read_stats=dataset_read_stats,
                dataset_ids=dataset_ids,
                state=state,
                element_info=element_info,
                peaks=peaks,
                peak_modes=peak_modes,
                start=start,
                feature_settings=feature_settings_payload,
                publish_keys=own_publish_keys,
                window_peaks_by_key=window_peaks_by_key,
            )
            for key, result in results.items():
                rows = [r for r in all_compact if r.get('_cluster_group') == key]
                dsid = next((r.get('_consensus_dataset_id') for r in rows), key)
                sources = record_sources(state.get_dataset(dsid), rows)
                if sources:
                    result['record_sources'] = {rid: src for rid, src in sources.items() if rid in result['assignments']}
            response['results'] = results
            payload = with_performance_sampling(response, update_state=True)
    else:
        results = assemble_cluster_all_results(
            fit_id=fit_id_resolved,
            assignments=assignments,
            dataset_read_ids=dataset_read_ids,
            dataset_read_stats=dataset_read_stats,
            dataset_ids=dataset_ids,
            state=None,
            element_info=element_info,
            peaks=peaks,
            peak_modes=peak_modes,
            start=start,
            feature_settings=feature_settings_payload,
            publish_keys=own_publish_keys,
            window_peaks_by_key=window_peaks_by_key,
        )
        for key, result in results.items():
            rows = [r for r in all_compact if r.get('_cluster_group') == key]
            dsid = next((r.get('_consensus_dataset_id') for r in rows), key)
            sources = record_sources(state.get_dataset(dsid), rows)
            if sources:
                result['record_sources'] = {rid: src for rid, src in sources.items() if rid in result['assignments']}
        response['results'] = results
        payload = with_performance_sampling(response)
        prep_by_ds = {
            key: payload["results"][key].get("preparation_sampling")
            for key in own_publish_keys
            if key in payload.get("results", {})
        }

        def apply_staged(commit_label_map=None):
            eff_assignments = assignments
            eff_element_info = element_info
            eff_cluster_model = dict(cluster_model_meta)
            if commit_label_map:
                eff_assignments = {
                    rid: (commit_label_map.get(int(c), int(c)) if int(c) >= 0 else int(c))
                    for rid, c in assignments.items()
                }
                if isinstance(element_info, dict):
                    eff_element_info = dict(element_info)
                    for map_key in ("cluster_patterns", "cluster_centroids"):
                        if isinstance(eff_element_info.get(map_key), dict):
                            eff_element_info[map_key] = {
                                commit_label_map.get(int(k), int(k)): v
                                for k, v in eff_element_info[map_key].items()
                            }
                for m_key in ("patterns", "centroids"):
                    if isinstance(eff_cluster_model.get(m_key), dict):
                        eff_cluster_model[m_key] = {
                            commit_label_map.get(int(k), int(k)): v
                            for k, v in eff_cluster_model[m_key].items()
                        }
            assemble_cluster_all_results(
                fit_id=fit_id_resolved,
                assignments=eff_assignments,
                dataset_read_ids=dataset_read_ids,
                cluster_model=eff_cluster_model,
                dataset_read_stats=dataset_read_stats,
                dataset_ids=dataset_ids,
                state=state,
                element_info=eff_element_info,
                peaks=peaks,
                peak_modes=peak_modes,
                start=start,
                feature_settings=feature_settings_payload,
                publish_keys=own_publish_keys,
                window_peaks_by_key=window_peaks_by_key,
            )
            for ds_key, prep_val in prep_by_ds.items():
                ds_obj = state.get_dataset(ds_key)
                if ds_obj is not None:
                    ds_obj.cluster_preparation_sampling = prep_val
                    ds_obj.cluster_is_preview = bool(getattr(req, 'is_preview', False))
                    prep_sampled = bool(
                        isinstance(prep_val, dict)
                        and (
                            prep_val.get('method') == 'displayed_reads_v1'
                            or int(prep_val.get('total_alignments') or 0) > int(prep_val.get('selected_names') or 0)
                        )
                    )
                    ds_obj.cluster_fit_sampled = bool(prep_sampled or (ds_key in capped_by_max_reads))

        staged_present_labels = {int(c) for c in assignments.values() if int(c) >= 0}
        if isinstance(element_info, dict):
            for _mk in ("cluster_patterns", "cluster_centroids"):
                if isinstance(element_info.get(_mk), dict):
                    staged_present_labels.update(int(k) for k in element_info[_mk].keys() if int(k) >= 0)
        apply_staged._present_labels = staged_present_labels
        payload["staged_fit_id"] = _stage_cluster_fit(
            state,
            initial_tokens or {},
            apply_staged,
            run_id=getattr(req, "staged_run_id", None),
        )
    timings.add("response_assembly", phase_start)
    return timings.attach(payload)


def record_sources(dataset, reads) -> dict:
    """Origins of fitted records, independently of the primary haplotype that places a lifted display row."""
    handle = getattr(getattr(dataset, 'live_lift', None), 'handle', None)
    if handle is None:
        return {}
    haps = getattr(handle, 'source_haplotype', {})
    labels = getattr(handle, 'haplotype_labels', {})
    out = {}
    for read in reads:
        contig = ((read.get('live_lift') or {}).get('source') or {}).get('contig')
        hap = haps.get(contig)
        rid = read.get('_original_id') or read.get('analysis_id') or read.get('id')
        if contig and hap and rid:
            out[rid] = dict(contig=contig, hap=labels.get(hap, hap))
    return out


def _fitted_metric_cohort(columnar, compact_reads, peak_modes, cluster_feature_rules) -> dict:
    """The exact molecule metric cohort of an ordinary fit (clustering_features ``fitted_metric_cohort``): the fitted
    compact reads, or the columnar engine's metric values (it keeps every fitted read's value per metric bit)."""
    from services.clustering_features import fitted_metric_cohort, metric_cohort_counts, molecule_metric_ids
    if columnar is None:
        return fitted_metric_cohort(compact_reads, peak_modes, cluster_feature_rules)
    if not molecule_metric_ids(peak_modes, cluster_feature_rules):
        return {}
    out: dict = {}
    for metric_id, values in (getattr(columnar, "metric_bits", None) or {}).values():
        out.setdefault(metric_id, metric_cohort_counts(values))
    return out


def fit_assignments(dataset) -> dict:
    """A dataset's stored assignments without the labels a cluster refill added (``cluster_refill_added``, while the
    stored map is still the one that pass wrote): what a saved session keeps (final 3.1.4 audit #6)."""
    stored = dict(getattr(dataset, "cluster_assignments", None) or {})
    written, added = getattr(dataset, "cluster_refill_added", None) or (None, {})
    if written is not getattr(dataset, "cluster_assignments", None) or not added:
        return stored
    return {rid: label for rid, label in stored.items() if not (rid in added and added[rid] == label)}


def refill_snapshot(dataset) -> Optional[dict]:
    """Portable snapshot of a dataset's active cluster refill layer, or None if no refill is live.

    Preserves the exact added assignments, working-set read IDs and metadata separately
    from ``fit_assignments(dataset)`` so sessions and checkpoints restore completed refill
    results without refitting while keeping fit-only exports and refill-off exact.
    """
    stored = getattr(dataset, "cluster_assignments", None)
    if not isinstance(stored, dict):
        return None
    written, added = getattr(dataset, "cluster_refill_added", None) or (None, None)
    meta = getattr(dataset, "cluster_refill_meta", None)
    if written is not stored or not isinstance(added, dict):
        return None
    if not added and not isinstance(meta, dict):
        return None
    meta_dict = dict(meta) if isinstance(meta, dict) else {}
    raw_wids = meta_dict.get("working_read_ids")
    working_ids = list(raw_wids) if isinstance(raw_wids, list) else sorted(stored.keys())
    return {
        "added_assignments": {str(k): int(v) for k, v in added.items()},
        "working_read_ids": working_ids,
        "working_count": int(meta_dict.get("working_count", len(working_ids))),
        "max_distance": meta_dict.get("max_distance"),
        "chrom": meta_dict.get("chrom"),
        "start": meta_dict.get("start"),
        "end": meta_dict.get("end"),
        "label_space": meta_dict.get("label_space") or getattr(dataset, "cluster_fit_id", None),
    }


import hashlib
import itertools
import threading
from contextlib import contextmanager
from contextvars import ContextVar

_PUBLISH_INSTANCE_COUNTER = itertools.count(1)
_PUBLISH_INSTANCE_LOCK = threading.Lock()
_PRE_QUEUE_PUBLISH_TOKENS: ContextVar[Optional[dict[str, str]]] = ContextVar("_PRE_QUEUE_PUBLISH_TOKENS", default=None)
_PRE_QUEUE_RESOLVED_TARGETS: ContextVar[Optional[tuple[str, ...]]] = ContextVar("_PRE_QUEUE_RESOLVED_TARGETS", default=None)


def _dataset_instance_id(ds) -> int:
    if ds is None:
        return 0
    inst = getattr(ds, "_publish_instance_id", None)
    if inst is not None:
        return int(inst)
    with _PUBLISH_INSTANCE_LOCK:
        inst = getattr(ds, "_publish_instance_id", None)
        if inst is None:
            inst = next(_PUBLISH_INSTANCE_COUNTER)
            try:
                setattr(ds, "_publish_instance_id", inst)
            except Exception:
                return id(ds)
        return int(inst)


def _dataset_identity_fingerprint(ds) -> str:
    """Fingerprint of in-place read-identity provenance (molecule_groups, joint_dedup, live_lift key)
    so provenance or live-lift setting changes always invalidate staged tokens without conflating
    cache-only mode switches (Round 29 H2 / Round 41 M4)."""
    from collections.abc import Mapping as _Mapping
    if ds is None:
        return ""
    mg_raw = getattr(ds, "molecule_groups", None) or ()
    if isinstance(mg_raw, _Mapping):
        mg = tuple(sorted((str(k), str(v)) for k, v in mg_raw.items()))
    elif isinstance(mg_raw, (list, tuple)):
        mg = tuple(sorted(
            tuple(str(x) for x in p) if isinstance(p, (list, tuple)) else (str(p),)
            for p in mg_raw
        ))
    else:
        mg = (str(mg_raw),) if mg_raw else ()
    jd = str(getattr(ds, "joint_dedup", "off") or "off")
    ll = getattr(ds, "live_lift", None)
    ll_key = None
    if ll is not None:
        # Evaluate live_lift.key() rather than hashing the bound method object so live-lift map
        # replacements invalidate staged tokens; fail closed with a fresh nonce if unavailable (Round 42 H8).
        key_fn = getattr(ll, "key", None)
        if callable(key_fn):
            try:
                ll_key = key_fn()
            except Exception:
                ll_key = f"unavailable:{uuid.uuid4().hex}"
        else:
            ll_key = key_fn
    # Include native file revisions (path, mtime_ns, size) so in-place BAM replacement at the same
    # path invalidates staged/deferred publication tokens (Round 43 H13).
    from services.background_work import file_identity as _file_identity
    ds_paths = list(getattr(ds, "paths", None) or ([getattr(ds, "path", None)] if getattr(ds, "path", None) else []))
    file_rev = _file_identity(ds_paths) if ds_paths else ()
    if not mg and jd == "off" and not ll_key and not file_rev:
        return ""
    return hashlib.blake2b(repr((mg, jd, ll_key, file_rev)).encode("utf-8", "surrogatepass"), digest_size=6).hexdigest()


def _dataset_publish_token(state, dataset_id: str) -> str:
    """Dataset-instance + identity-provenance + fit-revision + fit-id token validated on deferred
    publication and rollback. Uses a monotonic per-Dataset instance ID rather than cache-invalidation
    generation so mode switches and cache clears never masquerade as dataset replacement (Round 28 H2),
    while in-place provenance or live-lift changes always invalidate stale tokens (Round 29 H2)."""
    ds = state.get_dataset(dataset_id)
    inst = _dataset_instance_id(ds)
    ident = _dataset_identity_fingerprint(ds)
    rev = int(getattr(ds, "cluster_fit_revision", 0) or 0) if ds is not None else -1
    fit = getattr(ds, "cluster_fit_id", None) if ds is not None else None
    return f"{inst}:{ident}:{rev}:{fit or ''}"


def _notebook_filter_digest_from_raw(raw) -> str:
    if raw is None:
        return ""
    import json
    items = sorted(str(x) for x in raw if x)
    # JSON-encode list so empty restriction [] ("[]") never collides with literal QNAME "__empty__" (Round 41 M4).
    payload = json.dumps(items, separators=(",", ":"))
    return hashlib.blake2b(payload.encode("utf-8", "surrogatepass"), digest_size=8).hexdigest()


def _notebook_filter_digest(dataset_id: str, nb_filters=None) -> str:
    """Digest of the active server-side notebook read filter for ``dataset_id`` (empty string when unset)."""
    if nb_filters is None:
        from services.analysis_query import notebook_read_filters
        nb_filters = notebook_read_filters()
    return _notebook_filter_digest_from_raw(nb_filters.get(dataset_id))


def _dataset_scope_publish_token(state, dataset_id: str, nb_filters=None) -> str:
    """Publication guard token combining dataset ownership with the active server-side notebook
    filter digest. Always includes the ``|nb:`` suffix (even when empty) so staging records the
    exact scoring-time notebook restriction and can never adopt a filter activated mid-scoring
    (Round 35 H1 / Round 36 H1)."""
    base = _dataset_publish_token(state, dataset_id)
    nb = _notebook_filter_digest(dataset_id, nb_filters=nb_filters)
    return f"{base}|nb:{nb}"


def _strip_notebook_from_token(token: str) -> str:
    return str(token or "").split("|nb:", 1)[0]


def _token_notebook_part(token: str) -> str:
    s = str(token or "")
    if "|nb:" not in s:
        return ""
    return s.split("|nb:", 1)[1]


def _token_identity_part(token: str) -> str:
    parts = _strip_notebook_from_token(token).split(":", 2)
    return ":".join(parts[:2]) if len(parts) >= 2 else _strip_notebook_from_token(token)


def capture_workspace_publish_tokens(state) -> dict[str, str]:
    from services.analysis_query import notebook_filter_lock, notebook_read_filters
    from services.genome_loading import state_lock
    root = _staged_fits_root(state)
    with state_lock(root), notebook_filter_lock():
        nb_snap = notebook_read_filters()
        ds_map = getattr(root, "datasets", None) or {}
        return {ds_id: _dataset_scope_publish_token(root, ds_id, nb_filters=nb_snap) for ds_id in list(ds_map.keys())}


class _PreQueueTokens(dict):
    """Dict of dataset publish tokens carrying arrival-time alias bindings (e.g. 'primary')
    so queued dataset-keyed scope maps resolve against admission order rather than reordered
    live datasets (Round 41 H10)."""
    def __init__(self, data=(), *, alias_map: Optional[dict[str, str]] = None):
        super().__init__(data)
        self.alias_map: dict[str, str] = dict(alias_map or {})


_PRE_QUEUE_ALIAS_MAP: ContextVar[Optional[dict[str, str]]] = ContextVar("_PRE_QUEUE_ALIAS_MAP", default=None)


def _resolve_ds_id_prequeue(state, raw_key: str) -> str:
    key = str(raw_key)
    alias_map = _PRE_QUEUE_ALIAS_MAP.get()
    if alias_map is not None and key in alias_map:
        return alias_map[key]
    from services.query_params import resolve_dataset_id as _resolve_ds_id
    return _resolve_ds_id(state, key) or key


def _normalize_prequeue_str_map(state, raw_map: Optional[Mapping[str, Any]]) -> Optional[dict[str, str]]:
    if raw_map is None:
        return None
    out: dict[str, str] = {}
    for rk, rv in raw_map.items():
        if rv is None:
            continue
        resolved = _resolve_ds_id_prequeue(state, str(rk))
        out[resolved] = str(rv)
    return out


def _normalize_prequeue_ds_map(state, raw_map: Optional[Mapping[str, Any]]) -> Optional[dict[str, list[str]]]:
    if raw_map is None:
        return None
    out: dict[str, list[str]] = {}
    for rk, rv in raw_map.items():
        if rv is None:
            continue
        resolved = _resolve_ds_id_prequeue(state, str(rk))
        vals = [str(x) for x in rv]
        if resolved in out:
            out[resolved] = list(dict.fromkeys([*out[resolved], *vals]))
        else:
            out[resolved] = vals
    return out


def capture_pre_queue_context(
    state,
    *,
    dataset_ids=None,
    dataset_id: Optional[str] = None,
    resolve_targets: bool = False,
) -> tuple[dict[str, str], Optional[tuple[str, ...]]]:
    """Atomically capture workspace publish tokens, arrival-time alias bindings, AND (optionally)
    the arrival-time resolved target dataset IDs under state_lock(root) so queued 'primary' or
    omitted requests cannot silently re-resolve to another dataset after reordering or removal
    (Round 31 H5 / Round 41 H10)."""
    from services.analysis_query import notebook_filter_lock, notebook_read_filters
    from services.genome_loading import state_lock
    root = _staged_fits_root(state)
    with state_lock(root), notebook_filter_lock():
        nb_snap = notebook_read_filters()
        ds_map = getattr(root, "datasets", None) or {}
        ds_order = list(ds_map.keys())
        # Resolve arrival-time 'primary' through the canonical resolver (respecting state.dataset_order)
        # so queued read_ids/exclude_read_ids always bind to the same dataset as targets (Round 42 H7).
        from services.query_params import resolve_dataset_id as _resolve_ds_id
        primary_id = _resolve_ds_id(state, "primary")
        alias_map = {"primary": primary_id} if primary_id else {}
        tokens = _PreQueueTokens(
            {ds_id: _dataset_scope_publish_token(root, ds_id, nb_filters=nb_snap) for ds_id in ds_order},
            alias_map=alias_map,
        )
        targets = None
        if resolve_targets:
            targets = tuple(resolve_dataset_ids(state, dataset_ids=dataset_ids, dataset_id=dataset_id))
    return tokens, targets


def _capture_initial_publish_tokens(
    state,
    dataset_ids: Iterable[str],
    *,
    check_pre_queue: bool = False,
    return_notebook_filters: bool = False,
):
    """Atomically validate pre-queue dataset identities and snapshot initial publish tokens
    AND active notebook filters in a single pass under state_lock(root) + notebook_filter_lock()
    so no dataset replacement or notebook ABA toggle can slip between validation, token capture,
    and scoring (Round 30 H1 + H2, Round 31 H3/H4/H5, Round 37 H1, Round 38 H1)."""
    from services.analysis_query import notebook_filter_lock, notebook_read_filters
    from services.genome_loading import state_lock
    root = _staged_fits_root(state)
    pre_queue = _PRE_QUEUE_PUBLISH_TOKENS.get() if check_pre_queue else None
    initial_tokens: dict[str, str] = {}
    with state_lock(root), notebook_filter_lock():
        nb_snapshot = {str(k): list(v) for k, v in notebook_read_filters().items()}
        for ds_id in dataset_ids:
            cur_tok = _dataset_scope_publish_token(root, ds_id, nb_filters=nb_snapshot)
            if pre_queue is not None:
                pre_tok = pre_queue.get(ds_id)
                # Compare the FULL scope publish token (instance + provenance + fit revision + fit id + notebook digest)
                # so queued operations cannot resurrect rolled-back fits, overwrite newer fits, or bypass a newly
                # activated notebook restriction (Round 32 H1 / Round 35 H1).
                if pre_tok is None or root.get_dataset(ds_id) is None or pre_tok != cur_tok:
                    return ({}, True, {}) if return_notebook_filters else ({}, True)
            initial_tokens[ds_id] = cur_tok
    return (initial_tokens, False, nb_snapshot) if return_notebook_filters else (initial_tokens, False)


_MAX_DYNAMIC_PUBLISH_GRANTS = 128


def _register_dynamic_publish_token_locked(
    root, ds_id: str, scope_token: str, assignments: Mapping[str, Any], *, label_space: Optional[str] = None,
) -> str:
    """Bind a dynamic-assignment publish token to the exact server-computed (read_id -> cluster)
    mapping and model label_space in a bounded LRU so subsequent publish_assignments can never
    inject uncomputed reads, alter cluster IDs, substitute models, or replay over a newer refill
    (Round 38 H3 / Round 39 H2 & H3)."""
    from collections import OrderedDict
    grants = root.__dict__.setdefault("_dynamic_publish_grants", OrderedDict())
    token = f"{scope_token}|dyn:{uuid.uuid4().hex[:16]}"
    grants[token] = {
        "dataset_id": str(ds_id),
        "scope_token": str(scope_token),
        "label_space": label_space,
        "assignments": {str(k): int(v) for k, v in (assignments or {}).items()},
        "consumed": False,
        "post_token": None,
    }
    grants.move_to_end(token)
    while len(grants) > _MAX_DYNAMIC_PUBLISH_GRANTS:
        grants.popitem(last=False)
    return token


@contextmanager
def with_pre_queue_publish_tokens(tokens: Optional[dict[str, str]], resolved_targets: Optional[tuple[str, ...]] = None):
    tok = _PRE_QUEUE_PUBLISH_TOKENS.set(tokens)
    tgt = _PRE_QUEUE_RESOLVED_TARGETS.set(resolved_targets)
    als = _PRE_QUEUE_ALIAS_MAP.set(getattr(tokens, "alias_map", None))
    try:
        yield
    finally:
        _PRE_QUEUE_ALIAS_MAP.reset(als)
        _PRE_QUEUE_RESOLVED_TARGETS.reset(tgt)
        _PRE_QUEUE_PUBLISH_TOKENS.reset(tok)


def run_assign_to_clusters_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    publish: bool = True,
) -> Dict[str, Any]:
    """Assign viewport reads to stored cluster patterns for dynamic clustering.

    ``publish=False`` (the headless figure's cluster refill) leaves the workspace's stored assignments as they are.
    Each result carries ``working_count``: the reads of the working set that were assigned (Unassigned included)."""
    from services.dynamic_clustering import check_max_distance
    publish = publish and getattr(req, "publish", True) is not False
    max_distance = check_max_distance(getattr(req, "max_distance", None))
    refill = getattr(req, "max_distance", None) is not None
    publish_assignments = getattr(req, "publish_assignments", None)
    if publish_assignments is not None:
        published_ids = []
        local_only_ids = []
        if publish:
            from services.analysis_query import notebook_filter_lock, notebook_read_filters
            from services.background_work import checkpoint
            from services.genome_loading import state_lock
            root = _staged_fits_root(state)
            with state_lock(root), notebook_filter_lock():
                checkpoint()  # Abort cleanly if client disconnected / cancelled before mutating cluster state.
                nb_snap = notebook_read_filters()
                grants = root.__dict__.get("_dynamic_publish_grants") or {}
                model_fit = getattr(req, "label_space", None)
                publish_tokens = getattr(req, "publish_tokens", None) or {}
                for ds_id, new_labels in publish_assignments.items():
                    if not new_labels:
                        continue
                    dataset = root.get_dataset(ds_id)
                    if not dataset:
                        continue
                    expected_token = publish_tokens.get(ds_id)
                    if not expected_token:
                        continue
                    grant = grants.get(str(expected_token))
                    if not grant or grant.get("dataset_id") != ds_id:
                        continue
                    # Grant must match the exact model label_space it was computed under (Round 39 H2).
                    if grant.get("label_space") != model_fit:
                        continue
                    # Every published (read_id -> label) MUST match the exact server-computed assignment
                    # that issued this token; reject fabricated reads or altered cluster IDs (Round 38 H3).
                    allowed_assignments = grant.get("assignments") or {}
                    clean_new = {str(k): int(v) for k, v in new_labels.items()}
                    if any(
                        rid not in allowed_assignments or allowed_assignments[rid] != lab
                        for rid, lab in clean_new.items()
                    ):
                        continue
                    cur_scope_tok = _dataset_scope_publish_token(root, ds_id, nb_filters=nb_snap)
                    if grant.get("consumed"):
                        # Allow an idempotent retry ONLY if nothing mutated the dataset since this
                        # grant was applied AND the submitted subset matches what was actually committed
                        # (Round 39 H3 / Round 40 M3).
                        if grant.get("post_token") == cur_scope_tok and grant.get("applied_assignments") == clean_new:
                            published_ids.append(ds_id)
                        continue
                    if grant.get("scope_token") != cur_scope_tok:
                        continue
                    stored_fit = getattr(dataset, "cluster_fit_id", None)
                    stored_any = bool(dataset.cluster_assignments)
                    compatible = not model_fit or stored_fit == model_fit or (not stored_fit and not stored_any)
                    if not compatible:
                        # Token matched (no dataset replacement/refit raced this pan), but the server holds
                        # a different fit (e.g. a restored saved clustering in the browser): do not mutate
                        # server assignments, and report local-only acceptance so the browser can still display it.
                        local_only_ids.append(ds_id)
                        continue
                    stored = dict(dataset.cluster_assignments or {})
                    written, prior = getattr(dataset, "cluster_refill_added", None) or (None, {})
                    if written is not dataset.cluster_assignments:
                        prior = {}
                    # Keep original fitted labels protected while recording newly projected dynamic
                    # labels as non-fitted additions so a subsequent focused refill with a strict
                    # max_distance cutoff classifies them accurately instead of protecting them as fitted.
                    fit = {rid: label for rid, label in stored.items() if not (rid in prior and prior[rid] == label)}
                    # Keep immutable fitted labels intact: dynamic reassignment only projects non-fitted reads.
                    dataset.cluster_assignments = {**stored, **clean_new, **fit}
                    next_prior = {
                        **{rid: label for rid, label in prior.items() if rid not in clean_new},
                        **{rid: label for rid, label in clean_new.items() if rid not in fit},
                    }
                    dataset.cluster_refill_added = (dataset.cluster_assignments, next_prior) if next_prior else None
                    if model_fit and not stored_fit:
                        dataset.cluster_fit_id = model_fit
                    # Advance fit revision and seal this grant so later strict refills invalidate replays (Round 39 H3 / Round 40 M3).
                    dataset.cluster_fit_revision = int(getattr(dataset, "cluster_fit_revision", 0) or 0) + 1
                    grant["consumed"] = True
                    grant["applied_assignments"] = dict(clean_new)
                    grant["post_token"] = _dataset_scope_publish_token(root, ds_id, nb_filters=nb_snap)
                    published_ids.append(ds_id)
        return {
            "results": {},
            "published": bool(publish),
            "published_datasets": published_ids,
            "local_only_datasets": local_only_ids,
        }
    t0 = time.time()
    sample_seed = normalize_sample_seed(req.sample_seed)
    pre_targets = _PRE_QUEUE_RESOLVED_TARGETS.get()
    resolved_ds_ids = list(pre_targets) if pre_targets is not None else resolve_dataset_ids(state, dataset_ids=req.dataset_ids)
    # Atomically validate pre-queue tokens and snapshot initial_tokens under state_lock BEFORE
    # scoring for BOTH publishing and deferred/unpublished /api/assign_to_clusters so queued jobs
    # never mutate or return publish_tokens for a replacement dataset (Round 30 H2, Round 31 H4 + H5).
    initial_tokens, stale_pre_queue, nb_snapshot = _capture_initial_publish_tokens(
        state, resolved_ds_ids, check_pre_queue=True, return_notebook_filters=True,
    )
    if stale_pre_queue:
        return {"results": {}, "published": False, "stale": True, "sample_seed": sample_seed, "cohorts": {}}
    from services.lift.capability import require_for_ids
    require_for_ids(state, resolved_ds_ids, "clustering")  # live-lift datasets: P2b

    views = getattr(req, "viewports", None) or []
    use_centroids = bool(getattr(req, "cluster_centroids", None))
    peaks, peak_modes = active_peak_regions(req.peak_regions, start)
    if not use_centroids and "tf" in peak_modes:
        # Mirror cluster_all combinatorial normalization: TF peaks map to accessibility (Round 32 M4).
        peak_modes = ["accessibility" if m == "tf" else m for m in peak_modes]
    all_window_modes = list(peak_modes)
    first_active_window = None
    for v in views:
        if getattr(v, "peak_regions", None):
            v_peaks, v_modes = active_peak_regions(v.peak_regions, v.start)
            if not use_centroids and "tf" in v_modes:
                v_modes = ["accessibility" if m == "tf" else m for m in v_modes]
            if v_peaks and first_active_window is None:
                first_active_window = (v_peaks, v_modes)
            all_window_modes.extend(v_modes)
    # Mirror cluster_all: when top-level peak_regions is empty and a viewport carries active peaks,
    # sibling viewports without explicit peak_regions inherit the first active window's offsets and
    # modes (Round 31 M4).
    if not peaks and first_active_window is not None:
        peaks, peak_modes = first_active_window
    has_any_peaks = bool(peaks) or first_active_window is not None
    if not has_any_peaks or (not req.cluster_patterns and not use_centroids):
        return {"results": {}}
    # The fit's molecule metric cohort (sent back with its patterns or centroids); absent for older models, whose
    # metric columns rank each view's reads against themselves as before.
    metric_cohort = getattr(req, "cluster_metric_cohort", None) or None

    need_meth = cluster_modes_need_methylation(all_window_modes) or any(getattr(v, "strand", None) for v in views)
    norm_assign_read_ids = _normalize_prequeue_ds_map(state, getattr(req, "read_ids", None))
    norm_assign_exclude_ids = _normalize_prequeue_ds_map(state, getattr(req, "exclude_read_ids", None))
    norm_assign_lift_hap = _normalize_prequeue_str_map(state, getattr(req, "lift_hap_by_dataset", None))
    query = AnalysisReadQuery.from_request(
        state,
        capability="clustering",
        lift_hap_by_dataset=norm_assign_lift_hap,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_ids=resolved_ds_ids,
        read_ids_by_dataset=None if views else norm_assign_read_ids,
        exclude_read_ids_by_dataset=norm_assign_exclude_ids,
        notebook_scope=True,
        notebook_filters_override=nb_snapshot,
        sample_seed=sample_seed,
        include_methylation=need_meth,
        include_layers=cluster_modes_need_layers(all_window_modes),
        requested_layers=cluster_modes_requested_layers(all_window_modes),
        include_layer_qualities=cluster_modes_need_layer_qualities(all_window_modes, req.cluster_feature_rules),
    )
    dataset_ids = query.dataset_ids
    cluster_rule_context = build_cluster_rule_context(state, query.chrom, start, end)

    results = {}
    if any(v.dataset_id not in dataset_ids or v.end <= v.start for v in views) or len({v.result_key for v in views}) != len(views):
        raise ValueError("Invalid dynamic clustering windows")
    jobs = [(v.dataset_id, v.result_key, v) for v in views] if views else [(d, d, None) for d in dataset_ids]
    from services.server_activity import track_activity
    refill_label = "Filling from all reads…" if refill else "Assigning reads to clusters…"
    panel_keys = [v.result_key for v in views if getattr(v, "result_key", None)] or None
    with track_activity(
        "refill", refill_label, state=state, datasets=dataset_ids, panels=panel_keys,
        phase="loading reads", background=not publish,
    ) as _refill_act:
        return _run_assign_to_clusters_tracked(
            state=state, req=req, chrom=chrom, start=start, end=end, spanning=spanning,
            publish=publish, max_distance=max_distance, refill=refill, t0=t0,
            sample_seed=sample_seed, metric_cohort=metric_cohort, query=query,
            dataset_ids=dataset_ids, cluster_rule_context=cluster_rule_context,
            use_centroids=use_centroids, jobs=jobs, results=results, activity=_refill_act,
            initial_tokens=initial_tokens, shared_peaks=peaks, shared_peak_modes=peak_modes,
        )


_REFILL_CACHE_MAX = 16
_REFILL_CACHE_INIT_LOCK = threading.Lock()


def _refill_assign_cache(state) -> tuple[threading.RLock, OrderedDict]:
    if not hasattr(state, "_refill_assign_cache_lock"):
        with _REFILL_CACHE_INIT_LOCK:
            if not hasattr(state, "_refill_assign_cache_lock"):
                state._refill_assign_cache_lock = threading.RLock()
                state._refill_assign_cache = OrderedDict()
    return state._refill_assign_cache_lock, state._refill_assign_cache


def _refill_cache_key(
    *,
    state,
    ds_id: str,
    job_chrom: str,
    job_start: int,
    job_end: int,
    spanning: bool,
    use_centroids: bool,
    job_peaks,
    job_modes,
    req,
    metric_cohort,
    max_distance,
    sample_seed: str,
    read_ids,
    dataset_read_ids,
    exclude_read_ids,
    lift_hap,
    strand,
) -> tuple:
    from services.dataset_generation import dataset_generation
    from services.nuc.store import nuc_identity
    from services.read_policy import ReadPolicy
    from services.working_sets import read_load_token

    ds = state.get_dataset(ds_id)
    gen = dataset_generation(state, ds_id)
    policy_key = ReadPolicy.capture(state).key()
    load_token = read_load_token(state, job_chrom)
    nuc_key = nuc_identity(ds) if ds is not None else ()
    model_payload = {
        "peaks": [[int(a), int(b)] for a, b in job_peaks],
        "modes": list(job_modes),
        "use_centroids": bool(use_centroids),
        "centroids": {str(k): v for k, v in sorted((getattr(req, "cluster_centroids", None) or {}).items(), key=lambda kv: str(kv[0]))}
        if use_centroids else None,
        "peak_widths": list(getattr(req, "cluster_peak_widths", None) or []) if use_centroids else None,
        "patterns": {str(k): v for k, v in sorted((getattr(req, "cluster_patterns", None) or {}).items(), key=lambda kv: str(kv[0]))}
        if not use_centroids else None,
        "subnuc": int(req.subnucleosomal_threshold),
        "acc": float(req.accessibility_threshold),
        "overlap_mode": str(getattr(req, "overlap_mode", "aggressive") or "aggressive"),
        "max_distance": max_distance,
        "feature_rules": req.cluster_feature_rules or [],
        "metric_cohort": metric_cohort or None,
    }
    model_digest = hashlib.sha256(
        json.dumps(model_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    scope_payload = {
        "read_ids": sorted({str(x) for x in read_ids}) if read_ids is not None else None,
        "dataset_read_ids": sorted({str(x) for x in dataset_read_ids}) if dataset_read_ids is not None else None,
        "exclude": sorted({str(x) for x in exclude_read_ids}) if exclude_read_ids else None,
        "lift_hap": lift_hap,
        "strand": strand,
        "seed": sample_seed,
    }
    scope_digest = hashlib.sha256(
        json.dumps(scope_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    perf_mode = (getattr(state, "performance", None) or {}).get("effective")
    max_working = getattr(state, "max_working_reads", None)
    return (
        ds_id, gen, job_chrom, int(job_start), int(job_end), bool(spanning),
        policy_key, load_token, nuc_key, perf_mode, max_working, model_digest, scope_digest,
    )


def _run_assign_to_clusters_tracked(
    *, state, req, chrom, start, end, spanning, publish, max_distance, refill, t0,
    sample_seed, metric_cohort, query, dataset_ids, cluster_rule_context,
    use_centroids, jobs, results, activity, initial_tokens=None, shared_peaks=None, shared_peak_modes=None,
) -> Dict[str, Any]:
    from services.workspace_generation import check_expected_generation
    start_gen = _start_cluster_generation(state)
    from services.circular_genome import circular_chrom_size, circular_region_wraps
    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.consensus_workflow import active as consensus_active
    from services.lift.capability import is_lifted as _is_lifted
    from services.read_endpoint import (
        build_direct_bam_reads,
        build_direct_bigbed_reads,
        display_bam_loader,
        load_direct_bigbed_marks,
        needs_direct_read_load,
        quality_filters_require_full_projection,
    )
    from services.read_metrics import sample_stable_by_id
    from services.read_pins import pinned_reads
    from services.read_policy import ReadPolicy
    from services.read_quality_filters import active_quality_filters
    from services.read_sampling import sample_level as _display_sample_level
    from services.working_sets import (
        _broad_cache_sync,
        broad_cache_topology,
        build_sampled_display_working_set,
        cap_working_reads_preserving_pins,
        conjunctive_filter_groups,
        effective_hide_uncalled,
        has_warm_unsampled_cache_entry,
        make_layer_key,
        read_load_token,
    )
    req_full_working_set = bool(getattr(req, "full_working_set", False))
    req_full_datasets = set(str(d) for d in (getattr(req, "full_working_set_datasets", None) or ()) if d)
    req_pin_ids = tuple(str(p) for p in (getattr(req, "pin_ids", None) or ()) if p)
    read_policy = ReadPolicy.capture(state)
    root = _staged_fits_root(state)
    if initial_tokens is None:
        initial_tokens, stale_pre_queue = _capture_initial_publish_tokens(
            state, dataset_ids, check_pre_queue=True,
        )
        if stale_pre_queue:
            return {"results": {}, "published": False, "stale": True, "sample_seed": sample_seed, "cohorts": query.cohort_descriptions}
    if shared_peaks is None or shared_peak_modes is None:
        shared_peaks, shared_peak_modes = active_peak_regions(req.peak_regions, start)
    outer_filter_groups = conjunctive_filter_groups.get()
    scored_keys: set[str] = set()
    cache_lock, assign_cache = _refill_assign_cache(state)
    refill_rules_cacheable = bool(refill) and not any(
        t.get("source") in ("footprint_class", "footprint_group")
        for r in (req.cluster_feature_rules or [])
        for t in (r.get("terms") or [])
        if isinstance(r, dict) and isinstance(t, dict)
    )
    req_rids_by_ds: dict[str, list[str]] = _normalize_prequeue_ds_map(state, getattr(req, "read_ids", None)) or {}
    req_excl_by_ds: dict[str, list[str]] = {
        k: list(v) for k, v in (getattr(query, "exclude_read_ids_by_dataset", None) or {}).items() if v
    }
    for _ek, _ev in (_normalize_prequeue_ds_map(state, getattr(req, "exclude_read_ids", None)) or {}).items():
        if _ev:
            req_excl_by_ds[_ek] = list(dict.fromkeys([*(req_excl_by_ds.get(_ek) or ()), *_ev]))

    for _j_idx, (ds_id, result_key, view) in enumerate(jobs):
        activity.update(phase="loading reads")
        job_chrom = state.translate_chrom(view.chrom) if view else query.chrom
        job_start = view.start if view else start
        job_end = view.end if view else end
        job_read_ids = view.read_ids if (view and view.read_ids is not None) else query.read_ids_for_dataset(ds_id)
        job_strand = getattr(view, "strand", None) if view else None
        job_lift_hap = getattr(view, "lift_hap", None) if view else None
        view_union_scopes = getattr(view, "union_scopes", None) if view is not None else None
        view_filter_groups = getattr(view, "filter_groups", None) if view is not None else None
        effective_filter_groups = list(view_filter_groups) if view_filter_groups is not None else (list(outer_filter_groups) if outer_filter_groups is not None else None)
        # Apply active server-side notebook filter and dataset-level req.read_ids independently for ALL
        # viewport assignment/refill jobs so adding viewports never drops top-level dataset restrictions (Round 34 M5 / Round 39 H4).
        nb_assign_ids = query.notebook_read_ids_for_dataset(ds_id)
        ignore_query_ids_assign = False
        if nb_assign_ids is not None and view is not None:
            effective_filter_groups = [*(effective_filter_groups or ()), [str(x) for x in nb_assign_ids if x]]
            ignore_query_ids_assign = True
        if view is not None and ds_id in req_rids_by_ds:
            effective_filter_groups = [*(effective_filter_groups or ()), [str(x) for x in req_rids_by_ds[ds_id] if x]]
            ignore_query_ids_assign = True
        if view is not None:
            _assign_excl = [
                *(getattr(view, "exclude_read_ids", None) or ()),
                *((getattr(req, "exclude_read_ids_by_view", None) or {}).get(result_key) or ()),
                *(req_excl_by_ds.get(ds_id) or ()),
            ]
            hidden_here_assign = list(dict.fromkeys(_assign_excl)) or None
        else:
            hidden_here_assign = req_excl_by_ds.get(ds_id) or None
        assign_structured_scope = None
        compiled_assign_structured = None
        if view is not None and view_union_scopes is not None:
            from services.read_selection import compile_scope_predicate, validate_scope_dict
            assign_structured_scope = validate_scope_dict({
                "union_scopes": view_union_scopes,
                "read_ids": view.read_ids,
                "exact_read_ids": bool(getattr(view, "exact_read_ids", False)),
                "filter_groups": effective_filter_groups,
                "exclude_read_ids": list(hidden_here_assign) if hidden_here_assign else None,
            })
            compiled_assign_structured = compile_scope_predicate(assign_structured_scope)
            ignore_query_ids_assign = True
        ds_full_working_set = req_full_working_set or (ds_id in req_full_datasets)
        if view is not None and getattr(view, "peak_regions", None):
            job_peaks, job_modes = active_peak_regions(view.peak_regions, job_start)
            if not use_centroids and "tf" in job_modes:
                job_modes = ["accessibility" if m == "tf" else m for m in job_modes]
        else:
            # Shared req.peak_regions are offsets from main `start`, applied at each window's
            # `job_start` — identical to cluster_all's window_groups contract (Round 30 M6).
            job_peaks, job_modes = shared_peaks, shared_peak_modes
        if not job_peaks:
            continue
        view_exact = bool(getattr(view, "exact_read_ids", False)) if view is not None else False
        job_cache_key = None
        if (
            refill_rules_cacheable
            and effective_filter_groups is None
            and assign_structured_scope is None
            and not view_exact
            and not int(getattr(state, "max_working_reads", 0) or 0)
            and not req_pin_ids
            and "build_working_set" not in state.__dict__
            and "build_working_set" not in query.__dict__
        ):
            job_cache_key = _refill_cache_key(
                state=state,
                ds_id=ds_id,
                job_chrom=job_chrom,
                job_start=job_start,
                job_end=job_end,
                spanning=spanning,
                use_centroids=use_centroids,
                job_peaks=job_peaks,
                job_modes=job_modes,
                req=req,
                metric_cohort=metric_cohort,
                max_distance=max_distance,
                sample_seed=sample_seed,
                read_ids=job_read_ids,
                dataset_read_ids=query.read_ids_for_dataset(ds_id),
                exclude_read_ids=hidden_here_assign,
                lift_hap=job_lift_hap,
                strand=job_strand,
            )
            with cache_lock:
                cached_entry = assign_cache.get(job_cache_key)
                if cached_entry is not None:
                    assign_cache.move_to_end(job_cache_key)
            if cached_entry is not None:
                results[result_key] = {
                    "assignments": dict(cached_entry["assignments"]),
                    "cluster_counts": dict(cached_entry["cluster_counts"]),
                    "filtered_read_ids": list(cached_entry["filtered_read_ids"]),
                    "working_count": int(cached_entry["working_count"]),
                    **({"record_sources": dict(cached_entry["record_sources"])} if cached_entry.get("record_sources") else {}),
                    **({"cohort": dict(cached_entry["cohort"])} if cached_entry.get("cohort") else {}),
                }
                activity.set_progress(
                    int(cached_entry["working_count"]),
                    int(cached_entry["working_count"]),
                    unit="reads",
                    force=True,
                )
                scored_keys.add(result_key)
                continue
        working_set = None
        full_exact_hit = False
        # Regular dynamic pan reassignment (not a subcluster refill) only needs the
        # display sample on deep BAMs when no compatible full cache entry is already warm
        # and the display is not in explicit full-working-set / direct mode.
        # Subcluster refills (refill=True), conjunctive filter_groups, and union_scopes always use the
        # full working-set path so every predicate is enforced before sampling (Round 27 M3 / Round 36 H3).
        if (
            not refill
            and not ds_full_working_set
            and not int(getattr(state, "max_working_reads", 0) or 0)
            and job_read_ids is None
            and effective_filter_groups is None
            and assign_structured_scope is None
            and not job_strand
            and not job_lift_hap
            and hasattr(state, "_broad_cache")
            and "build_working_set" not in state.__dict__
            and "build_working_set" not in query.__dict__
            and not state.__dict__.get("scan_registry")
        ):
            ds = state.get_dataset(ds_id)
            q_filters = list(active_quality_filters(state))
            sv_wraps = bool(circular_chrom_size(state, job_chrom)) and circular_region_wraps(
                job_start, job_end, circular_chrom_size(state, job_chrom),
            )
            direct_policy = ds is not None and needs_direct_read_load(
                ds,
                min_fp_quality=read_policy.min_fp_quality,
                hide_terminal_gaps=bool(read_policy.max_terminal_gap),
                terminal_gap_threshold=(read_policy.max_terminal_gap or 500),
                include_duplicates=read_policy.include_duplicates,
                include_qcfail=read_policy.include_qcfail,
                include_methylation=query.include_methylation,
            )
            if (
                ds is not None
                and getattr(ds, "data_type", None) == "bam"
                and not _is_lifted(ds)
                and not sv_wraps
                and not direct_policy
                and not consensus_active(state, ds_id, job_chrom, job_start, job_end)
                and not quality_filters_require_full_projection(q_filters)
            ):
                eff_hide = effective_hide_uncalled(ds, query.hide_uncalled)
                probe_lk = make_layer_key(query.include_layers, query.requested_layers)
                # Check in-memory compatible unsampled working-set & broad caches BEFORE probing BAM index.
                with pinned_reads(req_pin_ids):
                    full_exact_hit = has_warm_unsampled_cache_entry(
                        state,
                        ds,
                        ds_id,
                        job_chrom,
                        job_start,
                        job_end,
                        spanning=spanning,
                        min_footprints=query.min_footprints,
                        hide_uncalled=eff_hide,
                        include_methylation=query.include_methylation,
                        layer_key=probe_lk,
                        include_layer_qualities=bool(query.include_layer_qualities),
                        infer_legacy_layers=query.infer_legacy_layers,
                        legacy_nuc_min_size=query.legacy_nuc_min_size,
                        quality_filters=q_filters,
                        sample_seed=sample_seed,
                        terminal_bp=short_terminal_footprint_bp_for(state),
                        now=time.time(),
                        expand_wildcard=True,
                    )
                if not full_exact_hit and _display_sample_level(state, ds, job_chrom, job_start, job_end) > 0:
                    from services.read_stream import interactive_read
                    with interactive_read(), pinned_reads(req_pin_ids):
                        working_set, _ = build_sampled_display_working_set(
                            state, ds_id, job_chrom, job_start, job_end,
                            max_reads=0,
                            spanning=spanning,
                            min_footprints=query.min_footprints,
                            hide_uncalled=query.hide_uncalled,
                            include_methylation=query.include_methylation,
                            include_layers=query.include_layers,
                            requested_layers=query.requested_layers,
                            include_layer_qualities=query.include_layer_qualities,
                            build_bam_reads=display_bam_loader(state, build_direct_bam_reads),
                            build_bigbed_reads=lambda *args, **kwargs: build_direct_bigbed_reads(
                                *args, **{"short_terminal_footprint_bp": short_terminal_footprint_bp_for(state), **kwargs},
                            ),
                            load_bigbed_marks=load_direct_bigbed_marks,
                            infer_legacy_layers=query.infer_legacy_layers,
                            legacy_nuc_min_size=query.legacy_nuc_min_size,
                            quality_filters=q_filters,
                            full_working_set=False,
                            elide_duplicate_nuc=False,
                            min_broad_multiplier=3,
                        )
                        cap = int(getattr(state, "max_working_reads", 0) or 0)
                        if cap > 0 and len(working_set.reads) > cap:
                            working_set.reads = cap_working_reads_preserving_pins(
                                working_set.reads, cap, seed=f"{sample_seed}:working_set:{ds_id}:{job_chrom}",
                            )
        hidden_here = hidden_here_assign
        hidden_drop = with_graph_record_keys(list(hidden_here)) if hidden_here else None
        if working_set is None:
            ws_read_ids = view.read_ids if (view is not None and view.read_ids is not None) else (None if ignore_query_ids_assign else query.read_ids_for_dataset(ds_id))
            if ws_read_ids is not None and hidden_drop and view_exact:
                ws_read_ids = [rid for rid in ws_read_ids if not read_matches_id_filter(str(rid), hidden_drop)]
            ws_kwargs = dict(
                chrom=view.chrom, start=view.start, end=view.end,
                read_ids=None if assign_structured_scope is not None else ws_read_ids,
                exact_read_ids=False if assign_structured_scope is not None else view_exact,
                lift_hap=view.lift_hap, strand=view.strand,
                ignore_query_read_ids=ignore_query_ids_assign,
            ) if view else {}
            if full_exact_hit:
                ws_kwargs["broad_prefetch_multiplier"] = 1
            refill_fitted: list[str] = []
            if refill and int(getattr(state, "max_working_reads", 0) or 0) > 0:
                view_fitted = getattr(view, "fitted_read_ids", None) if view is not None else None
                if view_fitted is not None:
                    refill_fitted = [str(rid) for rid in view_fitted if rid]
                else:
                    ds_fit = state.get_dataset(ds_id)
                    model_fit_req = getattr(req, "label_space", None)
                    stored_fit_ds = getattr(ds_fit, "cluster_fit_id", None) if ds_fit else None
                    if ds_fit is not None and result_key == ds_id and (not model_fit_req or not stored_fit_ds or stored_fit_ds == model_fit_req):
                        stored_map = ds_fit.cluster_assignments or {}
                        written_ref, prior_ref = getattr(ds_fit, "cluster_refill_added", None) or (None, {})
                        if written_ref is not ds_fit.cluster_assignments:
                            prior_ref = {}
                        refill_fitted = [
                            str(rid) for rid, lbl in stored_map.items()
                            if not (rid in prior_ref and prior_ref[rid] == lbl)
                        ]
                if hidden_drop and refill_fitted:
                    # Apply exclusions BEFORE fitted-member reservation so excluded fitted reads
                    # never consume cap slots (Round 26 M4).
                    refill_fitted = [rid for rid in refill_fitted if not read_matches_id_filter(rid, hidden_drop)]
            from services.working_sets import (
                excluding_read_ids,
                preserving_conjunctive_filter_groups,
                preserving_refill_fitted_ids,
                preserving_structured_read_scope,
            )
            with (
                pinned_reads(req_pin_ids),
                preserving_refill_fitted_ids(refill_fitted),
                excluding_read_ids(hidden_drop),
                preserving_structured_read_scope(assign_structured_scope) if assign_structured_scope is not None else preserving_conjunctive_filter_groups(effective_filter_groups),
            ):
                working_set = query.build_working_set(state, ds_id, **ws_kwargs)
        if not working_set.reads:
            if refill:
                results[result_key] = {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "working_count": 0}
                scored_keys.add(result_key)
            continue

        reads = working_set.reads if view is not None else query.filter_reads_for_dataset(ds_id, working_set.reads)
        if compiled_assign_structured is not None:
            from services.read_selection import read_matches_compiled_scope
            reads = [read for read in reads if read_matches_compiled_scope(read, compiled_assign_structured)]
        else:
            if view_exact and view is not None and view.read_ids is not None:
                from services.read_selection import read_id_keys
                exact_allowed = set(with_graph_record_keys(view.read_ids))
                reads = [
                    read for read in reads
                    if bool(read_id_keys(read) & exact_allowed)
                ]
            elif view is not None and view.read_ids is not None:
                from services.read_selection import filter_reads_by_ordinary_id_set
                reads = filter_reads_by_ordinary_id_set(reads, set(with_graph_record_keys(view.read_ids)))
            if hidden_drop:
                reads = [read for read in reads if not read_matches_id_filter(read, hidden_drop)]
            if effective_filter_groups is not None:
                from services.read_selection import compile_filter_groups, read_matches_compiled_groups
                compiled_eg = compile_filter_groups(effective_filter_groups)
                reads = [read for read in reads if read_matches_compiled_groups(read, compiled_eg)]
        if not reads:
            results[result_key] = {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "working_count": 0}
            if refill:
                scored_keys.add(result_key)
            continue
        # Saved footprint-class features look reads up by dataset and chromosome
        # (as cluster_all tags them); read IDs here are not dataset-prefixed.
        activity.update(phase="assigning reads", done=0, total=len(reads), unit="reads")
        reads = [prefix_compact_read({**read, '_consensus_dataset_id': ds_id, '_consensus_chrom': job_chrom}, ds_id) for read in reads]
        job_rule_context = (
            build_cluster_rule_context(state, job_chrom, job_start, job_end)
            if view is not None else cluster_rule_context
        )
        if use_centroids:
            results[result_key] = assign_reads_to_centroids(
                reads,
                job_peaks,
                req.cluster_centroids,
                req.cluster_peak_widths,
                region_start=job_start,
                subnucleosomal_threshold=req.subnucleosomal_threshold,
                peak_modes=job_modes,
                overlap_mode=getattr(req, "overlap_mode", "aggressive"),
                cluster_feature_rules=req.cluster_feature_rules,
                cluster_rule_context=job_rule_context,
                metric_cohort=metric_cohort,
                max_distance=max_distance,
            )
        else:
            results[result_key] = assign_reads_to_cluster_patterns(
                reads,
                job_peaks,
                req.cluster_patterns,
                region_start=job_start,
                subnucleosomal_threshold=req.subnucleosomal_threshold,
                accessibility_threshold=req.accessibility_threshold,
                peak_modes=job_modes,
                overlap_mode=getattr(req, "overlap_mode", "aggressive"),
                cluster_feature_rules=req.cluster_feature_rules,
                cluster_rule_context=job_rule_context,
                metric_cohort=metric_cohort,
                max_distance=max_distance,
            )

        assignments = results[result_key]["assignments"]
        results[result_key]["assignments"] = {split_prefixed_read_id(k, ds_id)[1]: v for k, v in assignments.items()}
        results[result_key]["filtered_read_ids"] = list(results[result_key]["assignments"])
        sources = record_sources(state.get_dataset(ds_id), working_set.reads)
        if sources:
            results[result_key]['record_sources'] = {rid: src for rid, src in sources.items()
                                                      if rid in results[result_key]['assignments']}
        if getattr(working_set, "lift_cohort", None):
            results[result_key]["cohort"] = working_set.lift_cohort
        results[result_key]["working_count"] = len(reads)
        activity.set_progress(len(reads), len(reads), unit="reads", force=True)
        scored_keys.add(result_key)
        if job_cache_key is not None:
            with cache_lock:
                assign_cache[job_cache_key] = {
                    "assignments": dict(results[result_key]["assignments"]),
                    "cluster_counts": dict(results[result_key]["cluster_counts"]),
                    "filtered_read_ids": list(results[result_key]["filtered_read_ids"]),
                    "working_count": int(results[result_key]["working_count"]),
                    **({"record_sources": dict(results[result_key]["record_sources"])} if results[result_key].get("record_sources") else {}),
                    **({"cohort": dict(results[result_key]["cohort"])} if results[result_key].get("cohort") else {}),
                }
                assign_cache.move_to_end(job_cache_key)
                while len(assign_cache) > _REFILL_CACHE_MAX:
                    assign_cache.popitem(last=False)

    from services.genome_loading import state_lock
    model_fit = getattr(req, "label_space", None)
    stale_datasets: list[str] = []
    if publish:
        from services.analysis_query import notebook_filter_lock, notebook_read_filters
        from services.background_work import checkpoint
        with state_lock(root), notebook_filter_lock():
            checkpoint()
            check_expected_generation(state, start_gen, context="Cluster refill")
            pub_nb = notebook_read_filters()
            # Snapshot token validity across every dataset in the request BEFORE mutating
            # any dataset so mid-flight dataset replacement or re-fit never corrupts the
            # replacement dataset (Round 27 H1 / Round 38 H1).
            valid_ds_ids = {
                ds_id for ds_id, expected_tok in initial_tokens.items()
                if root.get_dataset(ds_id) is not None and _dataset_scope_publish_token(root, ds_id, nb_filters=pub_nb) == expected_tok
            }
            stale_datasets = [ds_id for ds_id in initial_tokens if ds_id not in valid_ds_ids]
            for ds_id, result_key, _view in jobs:
                if result_key not in results:
                    continue
                if ds_id not in valid_ds_ids:
                    results.pop(result_key, None)
                    continue
                if result_key not in scored_keys:
                    continue
                dataset = root.get_dataset(ds_id)
                stored_fit = getattr(dataset, "cluster_fit_id", None) if dataset else None
                own_panel = result_key == ds_id
                if dataset and own_panel:
                    results[result_key]["publish_token"] = initial_tokens[ds_id]
                stored_any = bool(dataset.cluster_assignments) if dataset else False
                compatible = not model_fit or stored_fit == model_fit or (not stored_fit and not stored_any)
                if dataset and own_panel and compatible:
                    stored = dict(dataset.cluster_assignments or {})
                    new_labels = results[result_key]["assignments"]
                    written, prior = getattr(dataset, "cluster_refill_added", None) or (None, {})
                    if written is not dataset.cluster_assignments:
                        prior = {}
                    if refill:
                        fit = {rid: label for rid, label in stored.items() if not (rid in prior and prior[rid] == label)}
                        dataset.cluster_assignments = {**new_labels, **fit}
                        dataset.cluster_refill_added = (
                            dataset.cluster_assignments,
                            {rid: label for rid, label in new_labels.items() if rid not in fit},
                        )
                        dataset.cluster_refill_meta = {
                            "max_distance": max_distance,
                            "working_read_ids": sorted(new_labels.keys()),
                            "working_count": int(results[result_key].get("working_count", len(new_labels))),
                            "chrom": _view.chrom if _view else query.chrom,
                            "start": int(_view.start if _view else start),
                            "end": int(_view.end if _view else end),
                            "label_space": model_fit or getattr(dataset, "cluster_fit_id", None),
                        }
                    else:
                        fit = {rid: label for rid, label in stored.items() if not (rid in prior and prior[rid] == label)}
                        # A navigation projection (no cutoff) never relabels a read a live refill added:
                        # it stays the refill's, never the fit's (3.1.4 merge Codex #3); the next refill replaces it.
                        projected = {rid: label for rid, label in new_labels.items() if rid not in prior}
                        dataset.cluster_assignments = {**stored, **projected, **fit}
                        next_prior = {
                            **dict(prior),
                            **{rid: label for rid, label in projected.items() if rid not in fit},
                        }
                        dataset.cluster_refill_added = (dataset.cluster_assignments, next_prior) if next_prior else None
                        if not next_prior:
                            dataset.cluster_refill_meta = None
                    if model_fit and not stored_fit:
                        dataset.cluster_fit_id = model_fit
                    dataset.cluster_fit_revision = int(getattr(dataset, "cluster_fit_revision", 0) or 0) + 1
                    results[result_key]["publish_token"] = _dataset_scope_publish_token(root, ds_id, nb_filters=pub_nb)
    else:
        # Revalidate EVERY job's dataset (own panels AND copy panels) right before returning
        # so an earlier job's result never survives a mid-scoring replacement/refit during a later job.
        from services.analysis_query import notebook_filter_lock, notebook_read_filters
        with state_lock(root), notebook_filter_lock():
            ret_nb = notebook_read_filters()
            for ds_id, result_key, _view in jobs:
                if result_key not in results:
                    continue
                ds_now = root.get_dataset(ds_id)
                if ds_now is None or _dataset_scope_publish_token(root, ds_id, nb_filters=ret_nb) != initial_tokens.get(ds_id):
                    results.pop(result_key, None)
                    stale_datasets.append(ds_id)
                else:
                    results[result_key]["dataset_id"] = ds_id
                    if result_key == ds_id:
                        results[result_key]["publish_token"] = _register_dynamic_publish_token_locked(
                            root, ds_id, initial_tokens[ds_id], results[result_key]["assignments"],
                            label_space=model_fit,
                        )

    log_clustering_diagnostic(
        "  Dynamic cluster assignment: "
        f"{sum(len(r['assignments']) for r in results.values())} reads across "
        f"{len(dataset_ids)} datasets in {time.time() - t0:.2f}s"
    )
    out = {"results": results, "sample_seed": sample_seed, "cohorts": query.cohort_descriptions}
    if stale_datasets:
        out["stale"] = True
    return out


def run_cluster_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    dataset_id: str | None,
    min_footprints: int | None,
    sample_seed: str | None,
    cluster_compact_reads_impl=cluster_compact_reads,
    hide_uncalled: bool | None = None,
) -> Dict[str, Any]:
    """Cluster a single dataset for the backwards-compatible `/api/cluster` route."""
    pre_targets = _PRE_QUEUE_RESOLVED_TARGETS.get()
    if pre_targets is not None:
        if not pre_targets:
            return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}
        target_ds_id = pre_targets[0]
    else:
        resolved_targets = resolve_dataset_ids(state, dataset_id=dataset_id)
        if not resolved_targets:
            return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}
        target_ds_id = resolved_targets[0]
    initial_tokens, stale_pre_queue, nb_snapshot = _capture_initial_publish_tokens(
        state, [target_ds_id], check_pre_queue=True, return_notebook_filters=True,
    )
    if stale_pre_queue:
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "published": False, "stale": True}
    dataset_id = target_ds_id
    query = AnalysisReadQuery.from_request(
        state,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_id=dataset_id,
        notebook_scope=True,
        notebook_filters_override=nb_snapshot,
        sample_seed=sample_seed,
        min_footprints=min_footprints,
        hide_uncalled=hide_uncalled,
        include_methylation=False,
        include_layers=False,
        include_layer_qualities=False,
    )
    sample_seed = query.sample_seed
    if not query.dataset_ids:
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}

    dataset_id = query.dataset_ids[0]
    from services.server_activity import track_activity
    with track_activity("cluster_fit", "Clustering…", state=state, dataset=dataset_id, phase="loading reads"):
        return _run_cluster_endpoint_tracked(
            state=state, req=req, chrom=chrom, start=start, end=end, spanning=spanning,
            dataset_id=dataset_id, query=query, sample_seed=sample_seed,
            cluster_compact_reads_impl=cluster_compact_reads_impl,
            initial_tokens=initial_tokens,
        )


def _publish_single_dataset_fit(
    state,
    dataset_id: str,
    expected_ds,
    start_gen: int,
    *,
    assignments: dict,
    sorted_idx,
    peak_regions,
) -> None:
    from services.genome_loading import state_lock
    from services.workspace_generation import check_expected_generation
    with state_lock(state):
        check_expected_generation(state, start_gen, context="Cluster")
        dataset = state.get_dataset(dataset_id)
        if dataset is None or dataset is not expected_ds:
            return
        dataset.cluster_assignments = assignments
        dataset.cluster_fit_id = uuid.uuid4().hex
        dataset.cluster_fit_revision = uuid.uuid4().hex
        dataset.cluster_refill_added = None
        dataset.cluster_refill_meta = None
        dataset.cluster_model = None
        dataset.sorted_indices = sorted_idx
        dataset.cluster_element_info = None
        dataset.cluster_feature_settings = None
        dataset.cluster_peak_regions = peak_regions


def _run_cluster_endpoint_tracked(
    *, state, req, chrom, start, end, spanning, dataset_id, query, sample_seed, cluster_compact_reads_impl,
    initial_tokens=None,
) -> Dict[str, Any]:
    from services.genome_loading import state_lock
    from services.workspace_generation import check_expected_generation
    start_gen = _start_cluster_generation(state)
    cluster_random_state = random_state_from_seed(sample_seed, "cluster", "kmeans")
    root = _staged_fits_root(state)
    if initial_tokens is None:
        initial_tokens, stale_pre_queue = _capture_initial_publish_tokens(
            state, [dataset_id], check_pre_queue=True,
        )
        if stale_pre_queue:
            return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "published": False, "stale": True}
    dataset = root.get_dataset(dataset_id)
    if not dataset:
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}
    initial_token = initial_tokens[dataset_id]

    working_set = query.build_working_set(state, dataset_id)
    reads = query.filter_reads_for_dataset(dataset_id, working_set.reads) if working_set.reads else []
    if not reads:
        with state_lock(root):
            check_expected_generation(state, start_gen, context="Cluster")
            if _dataset_scope_publish_token(root, dataset_id) != initial_token:
                return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "published": False, "stale": True}
            ds_now = root.get_dataset(dataset_id)
            if ds_now is not None:
                _clear_dataset_cluster_fit(ds_now, fit_id=None, peak_regions=None)
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}

    # The last scan's peaks are offsets from its region's start: only valid there.
    stored = stored_peak_regions_for(state, query.chrom, start, end)
    peaks = [stored[i] for i in req.peak_indices if i < len(stored)] if req.peak_indices else stored
    if not peaks:
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [],
                "error": "No peaks scanned for this region; scan peaks here first"}

    filter_mode = getattr(req, "filter_mode", "either") or "either"
    if filter_mode in ("open", "closed"):
        # Only reads open (or closed) at the peaks are clustered, as the route documents.
        from services.filtering_endpoint import _read_passes_accessibility_filter
        reads = [
            read for read in reads
            if _read_passes_accessibility_filter(
                read, peaks, region_width=end - start, layer=None, filter_mode=filter_mode,
            )
        ]
        if not reads:
            with state_lock(root):
                check_expected_generation(state, start_gen, context="Cluster")
                if _dataset_scope_publish_token(root, dataset_id) != initial_token:
                    return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "published": False, "stale": True}
                ds_now = root.get_dataset(dataset_id)
                if ds_now is not None:
                    _clear_dataset_cluster_fit(ds_now, fit_id=None, peak_regions=None)
            return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [],
                    "sample_seed": sample_seed, "cluster_random_state": cluster_random_state}

    assignments, counts, sorted_idx, _ = cluster_compact_reads_impl(
        reads,
        peaks,
        start,
        req.k,
        method="kmeans",
        random_state=cluster_random_state,
    )

    with state_lock(root):
        check_expected_generation(state, start_gen, context="Cluster")
        if _dataset_scope_publish_token(root, dataset_id) != initial_token:
            return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "published": False, "stale": True}
        ds_now = root.get_dataset(dataset_id)
        if ds_now is None:
            return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": [], "published": False, "stale": True}
        ds_now.cluster_assignments = assignments
        # A fit of this dataset alone (services/clustering_results.py: cluster_fit_id).
        ds_now.cluster_fit_id = uuid.uuid4().hex
        ds_now.cluster_fit_revision = int(getattr(ds_now, "cluster_fit_revision", 0) or 0) + 1
        ds_now.sorted_indices = sorted_idx
        # This k-means run replaces any earlier clustering's metadata: no
        # combinatorial patterns, and the peaks it was built on (absolute).
        ds_now.cluster_element_info = None
        ds_now.cluster_feature_settings = None
        ds_now.cluster_preparation_sampling = None
        ds_now.cluster_refill_added = None
        ds_now.cluster_refill_meta = None
        ds_now.cluster_model = None
        ds_now.cluster_peak_regions = [
            {"start": start + int(peak[0]), "end": start + int(peak[1]), "mode": "accessibility"}
            for peak in peaks
        ]
    filtered_ids = [read["id"] for read in reads]

    return {
        "assignments": assignments,
        "cluster_counts": counts,
        "filtered_read_ids": filtered_ids,
        "sample_seed": sample_seed,
        "cluster_random_state": cluster_random_state,
    }


def run_cluster_expand_endpoint(
    *,
    state,
    req,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
) -> Dict[str, Any]:
    """Return reads from selected clusters for focused display/export."""
    t0 = time.time()
    query = AnalysisReadQuery.from_request(
        state,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_id=req.dataset_id,
        sample_seed=req.sample_seed,
    )
    sample_seed = query.sample_seed
    if not query.dataset_ids:
        return {"reads": [], "count": 0, "cluster_counts": {}, "sample_seed": sample_seed}

    dataset_id = query.dataset_ids[0]
    from services.server_activity import track_activity
    with track_activity("cluster_fit", "Updating clusters…", state=state, dataset=dataset_id, phase="expanding cluster"):
        return _run_cluster_expand_tracked(
            state=state, req=req, chrom=chrom, start=start, end=end, spanning=spanning,
            dataset_id=dataset_id, query=query, sample_seed=sample_seed, t0=t0,
        )


def _run_cluster_expand_tracked(
    *, state, req, chrom, start, end, spanning, dataset_id, query, sample_seed, t0,
) -> Dict[str, Any]:
    working_set = query.build_working_set(state, dataset_id)
    if not working_set.reads:
        return {"reads": [], "count": 0, "cluster_counts": {}, "sample_seed": sample_seed}

    cluster_ids = set(req.cluster_ids)
    dataset = state.get_dataset(dataset_id)
    # Prefer the frontend's active-branch assignments when supplied.
    assignment_overrides = getattr(req, "cluster_assignments", None) or {}
    # Explicit (even empty) overrides win; only an absent one falls back.
    override = assignment_overrides.get(dataset_id)
    cluster_assignments = override if override is not None else (dataset.cluster_assignments if dataset else {})
    if not cluster_assignments:
        return {"reads": [], "count": 0, "cluster_counts": {}, "sample_seed": sample_seed}

    cluster_reads = [
        read for read in working_set.reads
        if cluster_assignments.get(read["id"]) in cluster_ids
    ]

    cluster_counts = {}
    for read in cluster_reads:
        cluster_id = cluster_assignments.get(read["id"])
        cluster_counts[cluster_id] = cluster_counts.get(cluster_id, 0) + 1

    if len(cluster_reads) > req.max_reads:
        cluster_reads = sample_by_coverage(cluster_reads, req.max_reads, 0, end - start)

    cluster_reads.sort(key=lambda read: read["intervals"][0][0] if read["intervals"] else 0)

    log_clustering_diagnostic(
        f"Cluster expand: {len(cluster_reads)} reads from clusters {req.cluster_ids} in {time.time() - t0:.2f}s"
    )
    return {
        "reads": cluster_reads,
        "count": len(cluster_reads),
        "cluster_counts": {int(k): v for k, v in cluster_counts.items()},
        "total_in_clusters": sum(cluster_counts.values()),
        "sample_seed": sample_seed,
    }


def get_working_set_info_payload(
    *,
    state,
    chrom: str,
    start: int,
    end: int,
    dataset_id: str | None,
    spanning: bool,
    sample_seed: str | None,
) -> Dict[str, Any]:
    """Return working-set and cluster summary stats for a viewport."""
    # This only reports read COUNTS — it never reads layer/methylation payloads.
    # Loading them (the default) opens every companion file for the region, which
    # makes the cluster panel crawl on merged multi-layer datasets.
    query = AnalysisReadQuery.from_request(
        state,
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_id=dataset_id,
        sample_seed=sample_seed,
        include_methylation=False,
        include_layers=False,
        include_layer_qualities=False,
    )
    sample_seed = query.sample_seed
    empty = {
        "has_working_set": False,
        "working_count": 0,
        "total_spanning": 0,
        "total_overlapping": 0,
        "has_clusters": False,
        "cluster_count": 0,
        "sample_seed": sample_seed,
    }
    if not query.dataset_ids:
        return empty

    dataset_id = query.dataset_ids[0]
    working_set = query.build_working_set(state, dataset_id)
    if not working_set or not working_set.reads:
        return empty

    dataset = state.get_dataset(dataset_id)
    cluster_assignments = dataset.cluster_assignments if dataset else {}
    unique_clusters = len(set(cluster_assignments.values())) if cluster_assignments else 0

    return {
        "has_working_set": True,
        "working_count": len(working_set.reads),
        "total_spanning": working_set.total_spanning,
        "total_overlapping": working_set.total_overlapping,
        "has_clusters": bool(cluster_assignments),
        "cluster_count": unique_clusters,
        # Plain ints (numpy keys from value_counts() can't be JSON-encoded).
        "cluster_sizes": {int(k): int(v) for k, v in count_cluster_assignments(cluster_assignments).items()}
                         if cluster_assignments else {},
        "max_working_reads": state.max_working_reads,
        "sample_seed": sample_seed,
    }
