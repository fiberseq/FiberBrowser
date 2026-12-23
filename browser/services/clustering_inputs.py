"""Input preparation helpers for clustering endpoints."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np

from services.analysis_query import AnalysisReadQuery
from services.clustering_features import extract_features_from_compact


METHYLATION_CLUSTER_MODES = {"mod", "modification", "m6a", "m5c", "deam"}
PRIMARY_INTERVAL_CLUSTER_MODES = {"off", "accessibility"}


def cluster_modes_need_methylation(peak_modes: List[str]) -> bool:
    return any((mode or "").lower() in METHYLATION_CLUSTER_MODES for mode in peak_modes)


def _modes_need_all_layers(peak_modes: List[str]) -> bool:
    for mode in peak_modes:
        normalized = (mode or "").lower()
        if normalized.startswith("cluster_rule:"):
            return True
        if normalized in PRIMARY_INTERVAL_CLUSTER_MODES:
            continue
        if normalized in METHYLATION_CLUSTER_MODES:
            continue
        return True
    return False


def cluster_modes_need_layers(peak_modes: List[str]) -> bool:
    """Return True when feature extraction needs non-primary interval payloads.

    Accessibility features prefer a read's MSP calls when it has them, so an
    accessibility peak needs the MSP layer too: without it the same read gives
    a different feature depending on whether another peak happened to load layers.
    """
    if _modes_need_all_layers(peak_modes):
        return True
    return any((mode or "").lower() == "accessibility" for mode in peak_modes)


def cluster_modes_requested_layers(peak_modes: List[str]) -> list[str] | None:
    """The minimal layer subset feature extraction reads (None = every layer).

    Returning the exact needed layers lets cluster_all and assign_to_clusters hit
    compact_all's display-warmed ``_broad_cache`` entries (which are keyed by the
    visible layer_names subset such as ``('msp', 'nuc', 'tf')``) instead of missing
    on ``layer_key=None`` and re-decoding the BAM.
    """
    from services.clustering_features import NUC_REG_MODES
    layers: set[str] = set()
    for mode in peak_modes:
        raw = str(mode or "")
        normalized = raw.lower()
        if not normalized or normalized == "off" or normalized in METHYLATION_CLUSTER_MODES:
            continue
        if normalized.startswith(("cluster_rule:", "metric:", "molecule_metric:")):
            return None
        if normalized in ("accessibility", "msp", "fire"):
            layers.add("msp")
        elif normalized in ("tf", "tf_layer", "tf_density"):
            layers.add("tf")
        elif normalized in ("nuc", "nuc_layer"):
            layers.add("nuc")
        elif normalized in NUC_REG_MODES:
            layers.add("nucreg")
        elif normalized.startswith("nuc.size."):
            layers.add("nucsz")
        elif normalized.startswith(("nuc.seg.", "nuc.event.")):
            layers.add("nucseg")
        else:
            layers.add(raw)
    return sorted(layers) if layers else None


def _rule_needs_layer_qualities(rule: Any) -> bool:
    if not isinstance(rule, dict):
        return False
    source = str(rule.get("source") or "").lower()
    if source == "molecule_metric" or rule.get("moleculeMetric") or rule.get("molecule_metric"):
        return True
    from services.clustering_features import nuc_rule_conditions
    if nuc_rule_conditions(rule) is not None:
        return True
    gates = rule.get("qualityGates") or rule.get("quality_gates") or []
    if any(isinstance(gate, dict) and (gate.get("qualityName") or gate.get("quality_name")) for gate in gates):
        return True
    if _rule_needs_layer_qualities(rule.get("rule")) or _rule_needs_layer_qualities(rule.get("group")):
        return True
    for term in rule.get("terms") or []:
        if not isinstance(term, dict):
            continue
        if _rule_needs_layer_qualities(term):
            return True
    return False


def cluster_modes_need_layer_qualities(
    peak_modes: List[str],
    cluster_feature_rules: Any = None,
) -> bool:
    """Return True only when clustering features actually inspect layer quality arrays.

    Active global ``state.quality_filters`` are auto-upgraded to
    ``include_layer_qualities=True`` inside ``working_sets.py``. Passing False
    here when features only read intervals lets clustering, refill, sorting,
    and projection hit display-warmed ``_broad_cache`` entries without re-decoding.
    """
    from services.clustering_features import NUC_MODE_PREFIXES, NUC_REG_MODES, _feature_rule_map
    rule_map = _feature_rule_map(cluster_feature_rules) if cluster_feature_rules else {}
    for mode in peak_modes:
        raw = str(mode or "")
        normalized = raw.lower()
        if (
            normalized in NUC_REG_MODES
            or normalized.startswith(NUC_MODE_PREFIXES)
            or normalized.startswith(("metric:", "molecule_metric:"))
        ):
            return True
        if normalized.startswith("cluster_rule:"):
            rule_id = raw.split(":", 1)[1] if ":" in raw else ""
            rule = rule_map.get(rule_id)
            if rule is None or _rule_needs_layer_qualities(rule):
                return True
    return False


def active_peak_regions(peak_regions: List[Any], region_start: int) -> tuple[list[list[int]], list[str]]:
    """Convert absolute request peak regions to active region-relative peaks."""
    peaks = []
    peak_modes = []
    for peak in peak_regions:
        mode = getattr(peak, "mode", "accessibility")
        if mode == "off":
            continue
        if mode == "tf_density":  # the peak scan's source name for the TF feature
            mode = "tf"
        peaks.append([int(getattr(peak, "start")) - region_start, int(getattr(peak, "end")) - region_start])
        peak_modes.append(mode)
    return peaks, peak_modes


_LEN_PREFIX_MARK = "\x00fbk:"


def encode_prefixed_read_id(dataset_key: str, original_id: str) -> str:
    """Internal joint-clustering key: preserves legacy 'key::id' when key contains no ':' while
    using length-prefixed encoding whenever a key contains ':' (e.g. 'd:' or 'd::copy')
    so no two dataset keys can ever collide (Round 28 H3 / Round 29 H3)."""
    key_str = str(dataset_key)
    if ":" not in key_str and not key_str.startswith(_LEN_PREFIX_MARK):
        return f"{key_str}::{original_id}"
    return f"{_LEN_PREFIX_MARK}{len(key_str)}:{key_str}:{original_id}"


def decode_prefixed_read_id(combined_id: str) -> Optional[tuple[str, str]]:
    """Decode an unambiguous length-prefixed internal key, or return None for legacy keys."""
    if isinstance(combined_id, str) and combined_id.startswith(_LEN_PREFIX_MARK):
        rest = combined_id[len(_LEN_PREFIX_MARK):]
        len_str, sep, tail = rest.partition(":")
        if sep and len_str.isdigit():
            klen = int(len_str)
            if len(tail) > klen and tail[klen] == ":":
                return tail[:klen], tail[klen + 1:]
    return None


def prefix_compact_read(read: dict, dataset_key: str) -> dict:
    """Return a shallow copy with a dataset-prefixed ID for joint feature matrices."""
    original_id = read.get("analysis_id") or read["id"]
    encoded = encode_prefixed_read_id(dataset_key, original_id)
    return {
        **read,
        "_original_id": original_id,
        **({"analysis_id": encoded} if read.get("analysis_id") else {}),
        "id": encoded,
    }


def split_prefixed_read_id(read_id: str, fallback_dataset: str) -> tuple[str, str]:
    decoded = decode_prefixed_read_id(read_id)
    if decoded is not None:
        return decoded
    parts = read_id.split("::", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return fallback_dataset, read_id


def collect_assigned_feature_rows(
    state,
    dataset_ids: List[str],
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    assignments_by_dataset: Dict[str, Dict[str, int]],
    peaks: list[list[int]],
    peak_modes: list[str],
    subnucleosomal_threshold: int,
    sample_seed: str,
    cluster_feature_rules: list[dict[str, Any]] | None = None,
    cluster_rule_context: dict[str, Any] | None = None,
    query: AnalysisReadQuery | None = None,
    metric_cohort: dict | None = None,
) -> tuple[list[np.ndarray], list[tuple[str, str]], list[int]]:
    """Build feature rows for reads that already have cluster assignments.

    ``metric_cohort``: the fit's molecule metric cohort (clustering_features ``fitted_metric_cohort``), so a metric
    column ranks every dataset's reads against the reads the clustering was fitted on. None: each dataset's reads
    rank against themselves."""
    from services.lift.capability import require_for_ids
    require_for_ids(state, dataset_ids, "clustering")
    include_methylation = cluster_modes_need_methylation(peak_modes)
    include_layers = cluster_modes_need_layers(peak_modes)
    requested_layers = cluster_modes_requested_layers(peak_modes)
    include_layer_qualities = cluster_modes_need_layer_qualities(peak_modes, cluster_feature_rules)
    query = query or AnalysisReadQuery.from_request(
        state,
        capability="clustering",
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_ids=dataset_ids,
        sample_seed=sample_seed,
        include_methylation=include_methylation,
        include_layers=include_layers,
        requested_layers=requested_layers,
        include_layer_qualities=include_layer_qualities,
    )
    dataset_ids = query.dataset_ids

    all_features = []
    all_read_ids = []
    all_assignments = []

    for ds_id in dataset_ids:
        ds_assignments = assignments_by_dataset.get(ds_id, {})
        if not ds_assignments:
            continue

        requested = query.read_ids_for_dataset(ds_id)
        from services.read_selection import read_matches_id_filter
        from services.cluster_sample import using_assigned_cluster_reads
        allowed = set(requested) if requested is not None else None
        assigned_scope = [read_id for read_id in ds_assignments
                          if allowed is None or read_matches_id_filter(read_id, allowed)]
        with using_assigned_cluster_reads():
            working_set = query.build_working_set(state, ds_id, read_ids=assigned_scope, exact_read_ids=True)
        if not working_set.reads:
            continue

        assigned_ids = set(ds_assignments.keys())
        # Enforce exact membership so dissolve / auto-cull never admit unfitted numeric-suffix
        # siblings (e.g. r_1 alongside fitted r) under fallback label -1 (Round 29 M2).
        reads_to_use = [
            read for read in working_set.reads
            if (read.get("analysis_id") in assigned_ids) or (read.get("id") in assigned_ids)
        ]
        if not reads_to_use:
            continue

        feature_kwargs = {}
        if cluster_feature_rules is not None:
            feature_kwargs["cluster_feature_rules"] = cluster_feature_rules
        if cluster_rule_context is not None:
            feature_kwargs["cluster_rule_context"] = cluster_rule_context
        if metric_cohort:
            feature_kwargs["metric_cohort"] = metric_cohort
        features, read_ids, _, _ = extract_features_from_compact(
            # Saved footprint-class features look reads up by dataset and chromosome.
            [prefix_compact_read({**read, '_consensus_dataset_id': ds_id, '_consensus_chrom': query.chrom}, ds_id)
             for read in reads_to_use],
            peaks,
            start,
            step=10,
            subnucleosomal_threshold=subnucleosomal_threshold,
            peak_modes=peak_modes,
            **feature_kwargs,
        )

        if features.size == 0:
            continue

        for i, read_id in enumerate(read_ids):
            ds, original_id = split_prefixed_read_id(read_id, ds_id)
            if original_id not in ds_assignments:
                continue
            all_features.append(features[i])
            all_read_ids.append((ds, original_id))
            all_assignments.append(ds_assignments[original_id])

    return all_features, all_read_ids, all_assignments
