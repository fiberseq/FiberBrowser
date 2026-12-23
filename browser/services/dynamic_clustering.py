"""Dynamic cluster assignment helpers."""
from __future__ import annotations
from services.read_columns import IntColumn
from services.read_selection import read_body_spans, body_overlap
from services.read_metrics import read_covers_regions

import numpy as np

from services.clustering_features import (
    class_aware_pattern_slices, extract_features_from_compact, extract_features_grouped,
    uses_nucleosome_inputs,
)

UNASSIGNED_CLUSTER_ID = -1

# Cluster refill (assigning a whole working set to a stored fit): a read farther than this from every cluster stays
# Unassigned. The distance is the mean squared difference over the read's observed feature columns, 0-1: for binary
# patterns the (covered-bp weighted) share of mismatched elements, for centroids the mean of (feature - centroid)^2.
# 0.5: a read disagrees with its nearest cluster on more than half its signal, worse than a coin flip against a 0/1
# profile. None or >= 1 keeps every read (dynamic reassignment's rule).
DEFAULT_REFILL_MAX_DISTANCE = 0.5


def check_max_distance(value):
    """A distance cutoff (0-1) or None (no cutoff)."""
    if value is None:
        return None
    value = float(value)
    if not (0.0 <= value <= 1.0) or value != value:
        raise ValueError(f"max_distance must be between 0 and 1 (got {value})")
    return None if value >= 1.0 else value


def compute_cluster_centroids_from_compact(
    compact_reads: list[dict],
    peaks: list[list[int]],
    region_start: int,
    assignments: dict,
    *,
    subnucleosomal_threshold: int,
    peak_modes: list[str] | None = None,
    cluster_feature_rules: list[dict] | None = None,
    cluster_rule_context: dict | None = None,
    window_groups: dict | None = None,
) -> tuple[dict[int, list[float]], list[int]]:
    """Per-cluster mean feature vector (centroid) for nearest-centroid reassignment.

    Returns ``(centroids, peak_widths)`` where centroids maps cluster id ->
    feature-space mean and peak_widths gives the per-peak feature-column counts
    (needed to mask partial-overlap reads during aggressive reassignment).
    """
    features, read_ids, peak_widths, _ = extract_features_grouped(
        compact_reads,
        peaks,
        region_start,
        window_groups,
        step=10,
        subnucleosomal_threshold=subnucleosomal_threshold,
        peak_modes=peak_modes,
        cluster_feature_rules=cluster_feature_rules,
        cluster_rule_context=cluster_rule_context,
    )
    return compute_cluster_centroids_from_features(features, read_ids, peak_widths, assignments)


def compute_cluster_centroids_from_features(features, read_ids, peak_widths, assignments):
    """Reuse the fitting features while preserving per-row summation and ID semantics."""
    if features.size == 0:
        return {}, list(peak_widths)

    sums: dict[int, np.ndarray] = {}
    counts: dict[int, int] = {}
    for idx, read_id in enumerate(read_ids):
        cluster = assignments.get(read_id)
        if cluster is None:
            continue
        cluster = int(cluster)
        if cluster == UNASSIGNED_CLUSTER_ID:
            continue
        if cluster not in sums:
            sums[cluster] = np.zeros(features.shape[1], dtype=np.float64)
            counts[cluster] = 0
        sums[cluster] += features[idx]
        counts[cluster] += 1

    centroids = {
        cluster: (sums[cluster] / counts[cluster]).astype(np.float32).tolist()
        for cluster in sums
        if counts[cluster] > 0
    }
    return centroids, list(peak_widths)


def assign_reads_to_centroids(
    reads: list[dict],
    peaks: list[list[int]],
    centroids: dict,
    peak_widths: list[int] | None,
    *,
    region_start: int = 0,
    subnucleosomal_threshold: int,
    peak_modes: list[str] | None = None,
    overlap_mode: str = "conservative",
    cluster_feature_rules: list[dict] | None = None,
    cluster_rule_context: dict | None = None,
    metric_cohort: dict | None = None,
    max_distance: float | None = None,
) -> dict:
    """Assign reads to the nearest cluster centroid (kmeans-style redistribution).

    ``max_distance``: a read whose mean squared difference to its nearest centroid (over its observed columns) is
    above it stays Unassigned (-1); None: none (``DEFAULT_REFILL_MAX_DISTANCE`` is the refill's default).

    ``metric_cohort``: the fit's molecule metric cohort (clustering_features ``fitted_metric_cohort``), so a metric
    column ranks these reads against the reads the centroids were fitted on, not against each other (None: a model
    saved without one, ranked against these reads as before).

    ``overlap_mode``:
      - ``"conservative"``: a read must overlap EVERY clustering peak, otherwise
        it goes to the Unassigned (-1) bucket.
      - ``"aggressive"``: a read overlapping at least one peak is assigned using
        only feature dimensions at observed body positions. Holes within a
        peak are missing in both modes, rather than closed signal.
    """
    if not reads or not centroids or not peaks:
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}
    max_distance = check_max_distance(max_distance)

    centroid_keys = sorted(centroids, key=int)
    centroid_ids = [int(c) for c in centroid_keys]
    centroid_matrix = np.array([centroids[c] for c in centroid_keys], dtype=np.float64)

    if uses_nucleosome_inputs(peak_modes, cluster_feature_rules):
        from services.nuc.scalars import WITHOUT_CALLS_KEY
        reads = [r for r in reads if not r.get(WITHOUT_CALLS_KEY)]
        if not reads:
            return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}

    features, read_ids, feat_peak_widths, feat_modes = extract_features_from_compact(
        reads,
        peaks,
        region_start,
        step=10,
        subnucleosomal_threshold=subnucleosomal_threshold,
        peak_modes=peak_modes,
        cluster_feature_rules=cluster_feature_rules,
        cluster_rule_context=cluster_rule_context,
        metric_cohort=metric_cohort or None,
    )
    if features.size == 0:
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}

    widths = [int(w) for w in (peak_widths or feat_peak_widths)]
    # Centroid layout must match the current feature extraction or masking breaks.
    if centroid_matrix.shape[1] != features.shape[1] or widths != list(feat_peak_widths):
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}
    slices = class_aware_pattern_slices(widths, feat_modes, cluster_feature_rules)
    n_peaks = len(peaks)
    aggressive = overlap_mode == "aggressive"
    peak_bounds = [(int(ps), int(pe)) for ps, pe in peaks]
    slice_meta = [
        (peak_idx, offset, width, is_class, peak_bounds[peak_idx][0])
        for peak_idx, offset, width, is_class in slices
    ]

    n_reads, n_cols = features.shape
    obs_mask = np.zeros((n_reads, n_cols), dtype=np.bool_)
    eligible_indices: list[int] = []
    col_counts: list[int] = []
    assigned_by_idx = [UNASSIGNED_CLUSTER_ID] * n_reads

    min_peak_start = min(ps for ps, _ in peak_bounds)
    max_peak_end = max(pe for _, pe in peak_bounds)
    # Full-coverage fast path: a non-lifted read covering [min_peak_start, max_spatial_end)
    # observes every spatial sample point and every class column across all peaks.
    all_cols_count = features.shape[1]
    all_peaks_nonempty = all(pe > ps for ps, pe in peak_bounds)
    full_cols_expected: list[int] = []
    max_spatial_end = max_peak_end
    for peak_idx, offset, width, is_class in slices:
        if width <= 0:
            continue
        full_cols_expected.extend(range(offset, offset + width))
        if not is_class:
            max_spatial_end = max(max_spatial_end, peak_bounds[peak_idx][0] + (width - 1) * 10 + 1)
    can_batch_full = (
        all_peaks_nonempty
        and bool(full_cols_expected)
        and full_cols_expected == list(range(all_cols_count))
    )
    full_batch_indices: list[int] = []

    def _flush_full_batch() -> None:
        if not full_batch_indices:
            return
        idx_arr = np.asarray(full_batch_indices, dtype=np.intp)
        diff = features[idx_arr, None, :].astype(np.float64, copy=False) - centroid_matrix[None, :, :].astype(np.float64, copy=False)
        dist2 = np.sum(diff * diff, axis=2)
        nearest_arr = np.argmin(dist2, axis=1)
        if max_distance is not None:
            min_dist2 = dist2[np.arange(len(full_batch_indices)), nearest_arr]
            too_far = min_dist2 / all_cols_count > max_distance
            for orig_idx, n_i, reject in zip(full_batch_indices, nearest_arr.tolist(), too_far.tolist()):
                if not reject:
                    assigned_by_idx[orig_idx] = centroid_ids[n_i]
        else:
            for orig_idx, n_i in zip(full_batch_indices, nearest_arr.tolist()):
                assigned_by_idx[orig_idx] = centroid_ids[n_i]
        full_batch_indices.clear()

    for idx, read_id in enumerate(read_ids):
        read = reads[idx]
        if can_batch_full and not read.get("live_lift"):
            ivs = read.get("intervals")
            if type(ivs) is IntColumn:
                if ivs.width is not None and ivs.width >= 2 and len(ivs):
                    arr = ivs.array
                    if int(arr[0, 0]) <= min_peak_start and int(arr[-1, 1]) >= max_spatial_end:
                        full_batch_indices.append(idx)
                        if len(full_batch_indices) >= 2048:
                            _flush_full_batch()
                        continue
            elif ivs and isinstance(ivs, (list, tuple)) and len(ivs[0]) >= 2 and len(ivs[-1]) >= 2:
                if ivs[0][0] <= min_peak_start and ivs[-1][1] >= max_spatial_end:
                    full_batch_indices.append(idx)
                    if len(full_batch_indices) >= 2048:
                        _flush_full_batch()
                    continue

        intervals = read.get("intervals")
        if not intervals:
            continue
        spans = read_body_spans(read)
        if not spans:
            continue

        if len(spans) == 1:
            sa, sb = spans[0]
            overlaps = [sa < pe and sb > ps for ps, pe in peak_bounds]
        else:
            overlaps = [
                any(sa < pe and sb > ps for sa, sb in spans)
                for ps, pe in peak_bounds
            ]

        n_overlaps = sum(overlaps)
        if n_overlaps == 0 or (not aggressive and n_overlaps < n_peaks):
            continue

        row_mask = obs_mask[idx]
        row_cols = 0
        if len(spans) == 1:
            sa, sb = spans[0]
            for peak_idx, offset, width, is_class, left in slice_meta:
                if not overlaps[peak_idx] or width <= 0:
                    continue
                if is_class:
                    row_mask[offset:offset + width] = True
                    row_cols += width
                else:
                    lo = (sa - left + 9) // 10
                    if lo < 0:
                        lo = 0
                    hi = (sb - left + 9) // 10
                    if hi > width:
                        hi = width
                    if hi > lo:
                        row_mask[offset + lo:offset + hi] = True
                        row_cols += hi - lo
        else:
            for peak_idx, offset, width, is_class, left in slice_meta:
                if not overlaps[peak_idx] or width <= 0:
                    continue
                if is_class:
                    row_mask[offset:offset + width] = True
                else:
                    for sa, sb in spans:
                        lo = (sa - left + 9) // 10
                        if lo < 0:
                            lo = 0
                        hi = (sb - left + 9) // 10
                        if hi > width:
                            hi = width
                        if hi > lo:
                            row_mask[offset + lo:offset + hi] = True
            row_cols = int(row_mask.sum())

        if row_cols == 0:
            continue
        eligible_indices.append(idx)
        col_counts.append(row_cols)

    if eligible_indices:
        k_clusters = centroid_matrix.shape[0]
        chunk_size = max(64, min(2048, 2_000_000 // max(1, k_clusters * max(1, n_cols))))
        cmat64 = centroid_matrix.astype(np.float64, copy=False)
        for start_i in range(0, len(eligible_indices), chunk_size):
            batch_idx = eligible_indices[start_i:start_i + chunk_size]
            batch_counts = col_counts[start_i:start_i + chunk_size]
            idx_arr = np.asarray(batch_idx, dtype=np.intp)
            x_batch = features[idx_arr].astype(np.float64, copy=False)
            m_batch = obs_mask[idx_arr]
            diff = x_batch[:, None, :] - cmat64[None, :, :]
            diff *= m_batch[:, None, :]
            dist2 = np.sum(diff * diff, axis=2)
            nearest_arr = np.argmin(dist2, axis=1)
            for pos, orig_idx in enumerate(batch_idx):
                nearest = int(nearest_arr[pos])
                if max_distance is not None and float(dist2[pos, nearest]) / batch_counts[pos] > max_distance:
                    continue
                assigned_by_idx[orig_idx] = centroid_ids[nearest]

    _flush_full_batch()
    assignments: dict[str, int] = {}
    cluster_counts: dict[int, int] = {}
    for rid, cl in zip(read_ids, assigned_by_idx):
        assignments[rid] = cl
        cluster_counts[cl] = cluster_counts.get(cl, 0) + 1
    return {
        "assignments": assignments,
        "cluster_counts": cluster_counts,
        "filtered_read_ids": list(assignments.keys()),
    }


def build_pattern_to_cluster(cluster_patterns: dict) -> dict:
    """Invert cluster pattern payloads into tuple-pattern lookup keys."""
    return {
        tuple(pattern): int(cluster_id)
        for cluster_id, pattern in cluster_patterns.items()
    }


def read_peak_overlap_weights(read: dict, peaks: list[list[int]]) -> tuple[int, ...]:
    """Return per-peak overlap widths between one read and cluster-defining peaks."""
    intervals = read.get("intervals")
    if not intervals:
        return tuple(0 for _ in peaks)
    if type(intervals) is IntColumn:
        if intervals.width is None or intervals.width < 2:
            return tuple(0 for _ in peaks)
    elif not any(len(iv) >= 2 for iv in intervals):
        return tuple(0 for _ in peaks)
    spans = read_body_spans(read)
    if not spans:
        return tuple(0 for _ in peaks)
    if len(spans) == 1:
        a, b = spans[0]
        return tuple(max(0, min(int(pe), b) - max(int(ps), a)) for ps, pe in peaks)
    return tuple(
        sum(max(0, min(int(pe), b) - max(int(ps), a)) for a, b in spans)
        for ps, pe in peaks
    )


def read_accessibility_pattern(
    read: dict,
    peaks: list[list[int]],
    *,
    subnucleosomal_threshold: int,
    accessibility_threshold: float,
) -> tuple[int, ...]:
    """Compute the binary accessibility pattern used for dynamic clustering."""
    intervals = read.get("intervals", [])
    if not intervals:
        return tuple(0 for _ in peaks)

    pattern_bits = []

    for peak_start, peak_end in peaks:
        peak_width = peak_end - peak_start
        if peak_width <= 0:
            pattern_bits.append(0)
            continue

        if not read_covers_regions(read, [[peak_start, peak_end]]):
            pattern_bits.append(0)
            continue

        inaccessible_count = 0
        for iv_start, iv_end, iv_size in intervals:
            if iv_start >= peak_end:
                break
            if iv_size >= subnucleosomal_threshold:
                ov_start = max(iv_start, peak_start)
                ov_end = min(iv_end, peak_end)
                if ov_end > ov_start:
                    inaccessible_count += ov_end - ov_start

        accessibility = (peak_width - inaccessible_count) / peak_width
        pattern_bits.append(1 if accessibility > accessibility_threshold else 0)

    return tuple(pattern_bits)


def read_accessibility_pattern_by_overlap(
    read: dict,
    peaks: list[list[int]],
    *,
    subnucleosomal_threshold: int,
    accessibility_threshold: float,
) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Compute accessibility bits using only the read-overlapped part of each peak."""
    intervals = [iv for iv in read.get("intervals", []) if len(iv) >= 2]
    if not intervals:
        return tuple(0 for _ in peaks), tuple(0 for _ in peaks)

    read_start_rel = min(int(iv[0]) for iv in intervals if len(iv) >= 2)
    read_end_rel = max(int(iv[1]) for iv in intervals if len(iv) >= 2)
    pattern_bits = []
    overlap_weights = []

    for peak_start, peak_end in peaks:
        overlap_start = max(int(peak_start), read_start_rel)
        overlap_end = min(int(peak_end), read_end_rel)
        overlap_width = body_overlap(read, int(peak_start), int(peak_end))
        overlap_weights.append(overlap_width)
        if overlap_width <= 0:
            pattern_bits.append(0)
            continue

        inaccessible_count = 0
        for iv_start, iv_end, iv_size in intervals:
            if iv_start >= overlap_end:
                break
            if iv_size >= subnucleosomal_threshold:
                ov_start = max(iv_start, overlap_start)
                ov_end = min(iv_end, overlap_end)
                if ov_end > ov_start:
                    inaccessible_count += ov_end - ov_start

        accessibility = (overlap_width - inaccessible_count) / overlap_width
        pattern_bits.append(1 if accessibility > accessibility_threshold else 0)

    return tuple(pattern_bits), tuple(overlap_weights)


def pattern_distance(pattern, ref_pattern, overlap_weights=None) -> float:
    """The share (0-1) of a read's pattern elements that differ from ``ref_pattern``: weighted by the covered bp of
    each element when ``overlap_weights`` has any (elements the read doesn't cover don't count), else unweighted."""
    weights = tuple(overlap_weights or ())
    if any(w > 0 for w in weights):
        pairs = [(a, b, w) for a, b, w in zip(pattern, ref_pattern, weights) if w > 0]
        total = sum(w for _a, _b, w in pairs)
        return sum(w for a, b, w in pairs if a != b) / total if total else 0.0
    pairs = list(zip(pattern, ref_pattern))
    return sum(a != b for a, b in pairs) / len(pairs) if pairs else 0.0


def match_pattern_to_cluster(
    pattern: tuple[int, ...],
    pattern_to_cluster: dict,
    overlap_weights: tuple[int, ...] | None = None,
) -> int:
    """Return exact cluster match or closest cluster, optionally masking non-overlapped peaks."""
    weights = overlap_weights or ()
    has_overlap_weights = any(weight > 0 for weight in weights)
    if not has_overlap_weights and pattern in pattern_to_cluster:
        return pattern_to_cluster[pattern]

    min_dist = float("inf")
    min_full_dist = float("inf")
    closest_cluster = 0
    for ref_pattern, ref_cluster in pattern_to_cluster.items():
        if has_overlap_weights:
            dist = sum(
                weight
                for a, b, weight in zip(pattern, ref_pattern, weights)
                if weight > 0 and a != b
            )
        else:
            dist = sum(a != b for a, b in zip(pattern, ref_pattern))
        full_dist = sum(a != b for a, b in zip(pattern, ref_pattern))
        if (
            dist < min_dist
            or (dist == min_dist and full_dist < min_full_dist)
            or (dist == min_dist and full_dist == min_full_dist and ref_cluster < closest_cluster)
        ):
            min_dist = dist
            min_full_dist = full_dist
            closest_cluster = ref_cluster
    return closest_cluster


def assign_reads_to_cluster_patterns(
    reads: list[dict],
    peaks: list[list[int]],
    cluster_patterns: dict,
    *,
    region_start: int = 0,
    subnucleosomal_threshold: int,
    accessibility_threshold: float,
    peak_modes: list[str] | None = None,
    overlap_mode: str = "aggressive",
    cluster_feature_rules: list[dict] | None = None,
    cluster_rule_context: dict | None = None,
    metric_cohort: dict | None = None,
    max_distance: float | None = None,
) -> dict:
    """Assign reads to existing cluster patterns for dynamic clustering.

    ``max_distance`` as for centroids: here the covered-bp weighted share of the read's pattern elements that differ
    from the nearest pattern.

    Bits are computed exactly as the initial clustering does (the same feature
    extraction: 10-bp samples, FIRE/MSP calls when present, class bits), so a
    read keeps its pattern when nothing about it changed. A read covering only
    part of a peak is judged on the samples it covers.

    ``overlap_mode`` as for centroids: ``"conservative"`` sends a read that
    misses any clustering peak to Unassigned; ``"aggressive"`` assigns every
    read overlapping at least one peak. ``metric_cohort`` as for centroids: a
    molecule metric bit is the read's rank among the fitted reads.
    """
    from services.clustering_features import class_aware_pattern_slices

    step = 10
    pattern_to_cluster = build_pattern_to_cluster(cluster_patterns)
    assignments = {}
    cluster_counts = {}
    peak_modes = peak_modes or ["accessibility"] * len(peaks)

    features, read_ids, peak_widths, _ = extract_features_from_compact(
        reads,
        peaks,
        region_start,
        step=step,
        subnucleosomal_threshold=subnucleosomal_threshold,
        peak_modes=peak_modes,
        cluster_feature_rules=cluster_feature_rules,
        cluster_rule_context=cluster_rule_context,
        metric_cohort=metric_cohort or None,
    )
    if features.size == 0:
        return {"assignments": {}, "cluster_counts": {}, "filtered_read_ids": []}
    pattern_slices = class_aware_pattern_slices(peak_widths, peak_modes, cluster_feature_rules)
    conservative = overlap_mode == "conservative"
    max_distance = check_max_distance(max_distance)
    patterns_by_cluster = {cluster: pattern for pattern, cluster in pattern_to_cluster.items()}

    for read_idx, read_id in enumerate(read_ids):
        read = reads[read_idx]
        overlap_weights = read_peak_overlap_weights(read, peaks)
        missed = [weight <= 0 for weight in overlap_weights]
        if all(missed) or (conservative and any(missed)):
            assignments[read_id] = UNASSIGNED_CLUSTER_ID
            cluster_counts[UNASSIGNED_CLUSTER_ID] = cluster_counts.get(UNASSIGNED_CLUSTER_ID, 0) + 1
            continue
        pattern_bits = []
        for peak_idx, offset, width, is_class in pattern_slices:
            if width <= 0:
                pattern_bits.append(0)
                continue
            values = features[read_idx, offset:offset + width]
            if not is_class:
                # Sample j of a peak is at its left edge + j*step: keep the covered ones.
                sample_pos = int(peaks[peak_idx][0]) + step * np.arange(width)
                values = values[np.asarray([any(a <= p < b for a, b in read_body_spans(read)) for p in sample_pos])]
            threshold = 0.5 if is_class else accessibility_threshold
            pattern_bits.append(1 if values.size and values.mean() > threshold else 0)
        class_overlap_weights = [overlap_weights[i] for i, _, _, _ in pattern_slices]
        cluster = match_pattern_to_cluster(tuple(pattern_bits), pattern_to_cluster, class_overlap_weights)
        if max_distance is not None and pattern_distance(
                tuple(pattern_bits), patterns_by_cluster.get(cluster, ()), class_overlap_weights) > max_distance:
            cluster = UNASSIGNED_CLUSTER_ID
        assignments[read_id] = cluster
        cluster_counts[cluster] = cluster_counts.get(cluster, 0) + 1

    return {
        "assignments": assignments,
        "cluster_counts": cluster_counts,
        "filtered_read_ids": list(assignments.keys()),
    }
