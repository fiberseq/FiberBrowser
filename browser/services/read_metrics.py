"""Read-level sampling and metaprofile helpers.

These functions operate on compact read dictionaries and do not depend on
FastAPI state, file handles, or the server module.
"""
from __future__ import annotations

import heapq
import hashlib
from bisect import bisect_left, bisect_right
from typing import Optional

import numpy as np
from services.read_selection import read_body_spans, body_overlap
from services.clustering_features import nuc_item_matches, nuc_rule_conditions, nuc_size_index


DEFAULT_SAMPLE_SEED = "fiberbrowser-analysis"


def normalize_sample_seed(seed: Optional[str]) -> str:
    """Return the canonical user-visible sampling seed."""
    return (seed or DEFAULT_SAMPLE_SEED).strip() or DEFAULT_SAMPLE_SEED


def fill_small_gaps_in_read(read: dict, min_gap_size: int) -> dict:
    """Merge small internal gaps between footprint intervals."""
    intervals = read.get("intervals", [])
    if len(intervals) < 3:
        return read

    merged = []
    i = 0
    while i < len(intervals):
        curr = intervals[i]
        curr_start, curr_end, curr_size = curr

        if curr_size > 0:
            merged_start = curr_start
            merged_end = curr_end
            total_size = curr_size

            j = i + 1
            while j < len(intervals):
                next_start, next_end, next_size = intervals[j]
                # Only contiguous intervals join: a hole (a deletion the
                # loader split the calls at, services/sv_events.py) is a barrier.
                if next_start != merged_end:
                    break
                if next_size < 0:
                    gap_size = abs(next_size)
                    if j + 1 < len(intervals) and intervals[j + 1][2] > 0 and intervals[j + 1][0] == next_end:
                        if gap_size < min_gap_size:
                            merged_end = next_end
                            j += 1
                            continue
                        break
                    break

                merged_end = next_end
                total_size += next_size
                j += 1

            merged.append([merged_start, merged_end, total_size])
            i = j
        else:
            merged.append(curr)
            i += 1

    return {**read, "intervals": merged}


def compact_reads_to_dataframe(compact_reads, region_start, region_end):
    """Convert compact interval reads to a coarse per-position DataFrame."""
    import pandas as pd

    if not compact_reads:
        return pd.DataFrame()

    step = 10
    positions = list(range(region_start, region_end, step))

    rows = []
    read_ids = []
    for read in compact_reads:
        read_id = read.get("analysis_id") or read["id"]
        read_ids.append(read_id)

        row = np.full(len(positions), 2, dtype=np.float32)
        for interval_start, interval_end, size in read["intervals"]:
            if size <= 0:
                continue

            abs_start = region_start + interval_start
            abs_end = region_start + interval_end
            start_idx = max(0, (abs_start - region_start) // step)
            end_idx = min(len(positions), (abs_end - region_start) // step + 1)
            row[start_idx:end_idx] = size

        rows.append(row)

    df = pd.DataFrame(rows, columns=positions)
    df["read_id"] = read_ids
    return df


def read_covers_regions(read: dict, regions: list) -> bool:
    """Return True when a compact read fully covers every target region."""
    intervals = read.get("intervals") or []
    if not regions:
        return True
    if not intervals:
        return False

    targets = [(int(left), int(right)) for left, right in regions if right > left]
    if not targets:
        return True

    body_spans = read_body_spans(read)
    spans = sorted(
        (int(max(iv[0], a)), int(min(iv[1], b)))
        for iv in intervals if len(iv) >= 2 for a, b in body_spans
        if min(iv[1], b) > max(iv[0], a)
    )
    if not spans:
        return False

    for target_start, target_end in targets:
        cursor = target_start
        for span_start, span_end in spans:
            if span_end <= cursor:
                continue
            if span_start > cursor:
                return False
            cursor = max(cursor, span_end)
            if cursor >= target_end:
                break
        if cursor < target_end:
            return False

    return True


def filter_reads_covering_regions(reads: list, regions: list) -> list:
    """Filter compact reads to those fully covering every target region."""
    if not regions:
        return reads
    return [read for read in reads if read_covers_regions(read, regions)]


def sample_stable_by_id(reads: list, n: int, seed: str = DEFAULT_SAMPLE_SEED) -> list:
    """Deterministically sample reads by hashing read IDs.

    This is intended for analysis downsampling. Unlike coverage-priority display
    sampling, it avoids systematically favoring longer/high-coverage reads and
    gives stable cluster-ratio estimates for repeated requests.
    """
    if len(reads) <= n:
        return reads
    if n <= 0:
        return []

    def stable_key(item):
        idx, read = item
        read_id = str(read.get("analysis_id") or read.get("id", idx))
        digest = hashlib.blake2b(f"{seed}:{read_id}".encode(), digest_size=8).digest()
        return digest, read_id, idx

    ranked = sorted(enumerate(reads), key=stable_key)
    return [read for _, read in ranked[:n]]


def stable_seed_int(seed: str, *parts: object, bits: int = 31) -> int:
    """Convert a user seed + context into a process-stable integer seed."""
    normalized = normalize_sample_seed(seed)
    payload = ":".join([normalized, *(str(part) for part in parts)])
    digest = hashlib.blake2b(payload.encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big") % (2 ** bits)


def random_state_from_seed(seed: Optional[str], *parts: object, default: int = 42) -> int:
    """Derive a sklearn-compatible random_state from the shared sample seed.

    The canonical default seed preserves the historical random_state=42 so the
    branch remains behavior-compatible until a user explicitly changes the seed.
    """
    normalized = normalize_sample_seed(seed)
    if normalized == DEFAULT_SAMPLE_SEED:
        return int(default)
    return stable_seed_int(normalized, *parts)


def sample_by_coverage(reads: list, n: int, region_start: int, region_end: int) -> list:
    """Sample reads prioritizing maximum coverage of the region."""
    if len(reads) <= n:
        return reads

    region_width = region_end - region_start
    if region_width <= 0:
        return reads[:n]

    def read_coverage(read):
        intervals = read.get("intervals")
        if not intervals:
            return 0
        return body_overlap(read, 0, region_width) / region_width

    return heapq.nlargest(n, reads, key=read_coverage)


def compute_metaprofile_from_compact_reads(
    reads: list,
    region_width: int,
    min_size: int,
    max_size: int,
    layer: Optional[str] = None,
) -> np.ndarray:
    """Compute coverage-normalized footprint density from compact reads."""
    profile = np.zeros(region_width)
    coverage = np.zeros(region_width)

    all_starts = []
    all_ends = []
    all_sizes = []
    cov_starts = []
    cov_ends = []

    for read in reads:
        primary_intervals = read.get("intervals")
        if not primary_intervals:
            continue

        for a, b in read_body_spans(read):
            s_cov, e_cov = max(0, a), min(region_width, b)
            if e_cov > s_cov:
                cov_starts.append(s_cov)
                cov_ends.append(e_cov)

        profile_intervals = get_layer_intervals(read, layer) if layer else primary_intervals

        for interval in profile_intervals:
            if len(interval) < 2:
                continue
            all_starts.append(interval[0])
            all_ends.append(interval[1])
            all_sizes.append(interval[2] if len(interval) >= 3 else interval[1] - interval[0])

    if cov_starts:
        cov_s = np.array(cov_starts, dtype=np.intp)
        cov_e = np.array(cov_ends, dtype=np.intp)
        cov_diff = np.zeros(region_width + 1)
        np.add.at(cov_diff, cov_s, 1)
        np.add.at(cov_diff, cov_e, -1)
        coverage = np.cumsum(cov_diff[:region_width])

    if all_starts:
        starts = np.array(all_starts, dtype=np.intp)
        ends = np.array(all_ends, dtype=np.intp)
        sizes = np.array(all_sizes, dtype=np.intp)

        mask = (sizes > 0) & (sizes >= min_size) & (sizes <= max_size)
        fp_starts = np.clip(starts[mask], 0, region_width)
        fp_ends = np.clip(ends[mask], 0, region_width)
        valid = fp_ends > fp_starts

        if np.any(valid):
            fp_s = fp_starts[valid]
            fp_e = fp_ends[valid]
            fp_diff = np.zeros(region_width + 1)
            np.add.at(fp_diff, fp_s, 1)
            np.add.at(fp_diff, fp_e, -1)
            profile = np.cumsum(fp_diff[:region_width])

    coverage[coverage == 0] = 1
    return profile / coverage


def midpoint_in_regions(abs_midpoint: int, regions: list) -> bool:
    """Return True when an absolute coordinate falls within any region."""
    for r_start, r_end in regions:
        if r_start <= abs_midpoint < r_end:
            return True
    return False


def _get_interval_index(container: dict):
    """Return cached interval starts/ends compatible with working-set projection."""
    intervals = container.get("intervals") or []
    cached = container.get("_fiberbrowser_interval_index")
    cache_key = (id(intervals), len(intervals))
    if cached and cached[0] == cache_key:
        return intervals, cached[1], cached[2]

    starts = []
    ends = []
    positive_prefix = [0]
    positive_count = 0
    for interval in intervals:
        if len(interval) >= 2:
            starts.append(interval[0])
            ends.append(interval[1])
        else:
            starts.append(0)
            ends.append(0)
        if len(interval) > 2 and interval[2] > 0:
            positive_count += 1
        positive_prefix.append(positive_count)

    container["_fiberbrowser_interval_index"] = (
        cache_key,
        tuple(starts),
        tuple(ends),
        tuple(positive_prefix),
    )
    return intervals, container["_fiberbrowser_interval_index"][1], container["_fiberbrowser_interval_index"][2]


def _visible_intervals_from_container(container: dict, view_start: int, view_end: int):
    """Yield sorted intervals whose span overlaps the requested view."""
    intervals, starts, ends = _get_interval_index(container)
    if not intervals:
        return ()
    lo = bisect_right(ends, view_start)
    hi = bisect_left(starts, view_end, lo)
    return (intervals[idx] for idx in range(lo, hi))


def _layer_payload(read: dict, layer: str):
    layers = read.get("layers") or {}
    layer_data = layers.get(layer)
    if layer_data is None and layer == "fire":
        layer_data = layers.get("msp")
    elif layer_data is None and layer == "msp":
        layer_data = layers.get("fire")
    return layer_data


def nuc_layer_duplicates_primary(read: dict) -> bool:
    """Return whether read.layers.nuc is exactly the positive primary stream."""
    cached = read.get("_fiberbrowser_nuc_duplicates_primary")
    if cached is not None:
        return bool(cached)
    from services.read_columns import IntColumn
    layer = (read.get("layers") or {}).get("nuc") or {}
    layer_intervals = layer.get("intervals") or []
    raw_primary = read.get("intervals") or []
    layer_is_col = (
        type(layer_intervals) is IntColumn
        and layer_intervals.width is not None
        and layer_intervals.width >= 3
    )
    primary_is_col = (
        type(raw_primary) is IntColumn
        and raw_primary.width is not None
        and raw_primary.width >= 3
    )
    if layer_is_col and primary_is_col:
        pa = raw_primary.array
        la = layer_intervals.array
        pos_mask = pa[:, 2] > 0
        n_pos = int(pos_mask.sum())
        if la.shape[0] != n_pos:
            return False
        if n_pos == 0:
            return True
        if n_pos == pa.shape[0]:
            return bool(np.array_equal(pa[:, :3], la[:, :3]))
        return bool(np.array_equal(pa[pos_mask, :3], la[:, :3]))
    if primary_is_col:
        pa = raw_primary.array
        pos_mask = pa[:, 2] > 0
        n_pos = int(pos_mask.sum())
        if len(layer_intervals) != n_pos:
            return False
        if n_pos == 0:
            return True
        pos_rows = (pa[:, :3] if n_pos == pa.shape[0] else pa[pos_mask, :3]).tolist()
        for layer_iv, primary_iv in zip(layer_intervals, pos_rows):
            if len(layer_iv) < 3 or layer_iv[0] != primary_iv[0] or layer_iv[1] != primary_iv[1] or layer_iv[2] != primary_iv[2]:
                return False
        return True
    if layer_is_col:
        la = layer_intervals.array
        primary_intervals = [
            interval
            for interval in raw_primary
            if len(interval) >= 3 and interval[2] > 0
        ]
        if la.shape[0] != len(primary_intervals):
            return False
        if la.shape[0] == 0:
            return True
        for layer_iv, primary_iv in zip(la[:, :3].tolist(), primary_intervals):
            if layer_iv[0] != primary_iv[0] or layer_iv[1] != primary_iv[1] or layer_iv[2] != primary_iv[2]:
                return False
        return True
    primary_intervals = [
        interval
        for interval in raw_primary
        if len(interval) >= 3 and interval[2] > 0
    ]
    if len(layer_intervals) != len(primary_intervals):
        read["_fiberbrowser_nuc_duplicates_primary"] = False
        return False
    for layer_iv, primary_iv in zip(layer_intervals, primary_intervals):
        if len(layer_iv) < 3 or tuple(layer_iv[:3]) != tuple(primary_iv[:3]):
            read["_fiberbrowser_nuc_duplicates_primary"] = False
            return False
    read["_fiberbrowser_nuc_duplicates_primary"] = True
    return True


# Layers that are not footprints: accessibility and marks (deamination opportunities included), the nucleosome
# module's per-footprint annotations (nucsz repeats each footprint; nucseg holds segments), its per-molecule scalar
# groups, and the derived interval layers built over other calls: regularity tiles (nucreg) and patches (nucpatch)
# (services/nuc), and the scans' state groups over footprints (fpcls) and NFRs (nfrvar) (services/scan/overlay.py).
NON_FOOTPRINT_LAYERS = frozenset({"msp", "fire", "m6a", "mod", "m5c", "deam", "deam_opportunity", "nucsz", "nucseg",
                                  "nucmol", "nfrmol", "nucreg", "nucpatch", "fpcls", "nfrvar"})


def get_layer_intervals(read: dict, layer: Optional[str]):
    """Return primary intervals or intervals from a named compact-read layer."""
    if layer is None:
        return read.get("intervals", [])
    layers = read.get("layers") or {}
    if layer == "all_fp":
        out = []
        seen = set()
        non_fp_layers = NON_FOOTPRINT_LAYERS
        for layer_name, layer_data in layers.items():
            if layer_name in non_fp_layers:
                continue
            for interval in (layer_data or {}).get("intervals") or []:
                if len(interval) < 3:
                    continue
                key = (interval[0], interval[1], interval[2])
                if key in seen:
                    continue
                seen.add(key)
                out.append(interval)
        return out
    layer_data = _layer_payload(read, layer)
    if layer_data is None:
        # Older BAM compact payloads can expose raw FIRE intervals at the
        # top level; prefer layer.msp when present because it stores size and
        # aq quality in the normalized layer payload.
        if layer in {"fire", "msp"} and read.get("fire"):
            return read.get("fire", [])
        return []
    return layer_data.get("intervals", [])


def _normalized_profile_layer(layer: str) -> str:
    if layer == "msp":
        return "fire"
    if layer == "mod":
        return "m6a"
    return layer


def _interval_bin_diff(start_bins: np.ndarray, end_bins: np.ndarray, resolution: int) -> np.ndarray:
    """Build a coverage diff vector from start/end bin arrays."""
    starts = np.bincount(start_bins, minlength=resolution + 1)
    ends = np.bincount(end_bins + 1, minlength=resolution + 1)
    return (starts - ends).astype(np.float32, copy=False)


def _read_union_bin_diff(read_ids: np.ndarray, start_bins: np.ndarray, end_bins: np.ndarray, resolution: int) -> np.ndarray:
    """A diff vector in which each read adds the union of its intervals' bins (inclusive end bins), so a read counts
    at most once per bin however many of its intervals meet there (two calls sharing a bin used to count it twice)."""
    if read_ids.size == 0:
        return np.zeros(resolution + 1, dtype=np.float32)
    order = np.lexsort((start_bins, read_ids))
    reads_sorted = read_ids[order].astype(np.int64)
    starts = start_bins[order].astype(np.int64)
    ends = end_bins[order].astype(np.int64)
    # Running max of the end within each read: offset each read's ends past every earlier read's.
    offset = reads_sorted * (resolution + 2)
    reach = np.maximum.accumulate(ends + offset) - offset
    new_run = np.ones(starts.size, dtype=bool)
    new_run[1:] = (reads_sorted[1:] != reads_sorted[:-1]) | (starts[1:] > reach[:-1])
    run_starts = starts[new_run]
    run_last = np.flatnonzero(np.r_[new_run[1:], True])
    run_ends = reach[run_last]
    return _interval_bin_diff(run_starts.astype(np.intp), run_ends.astype(np.intp), resolution)


def _profile_values_for_json(values: np.ndarray) -> list[float]:
    return np.round(values.astype(np.float64, copy=False), 6).tolist()


def compute_compact_metaprofile_payload(
    reads: list,
    region_width: int,
    layers: Optional[list[str]] = None,
    *,
    max_bins: int = 500,
    include_legacy_profiles: bool = True,
    coordinate_offset: int = 0,
) -> dict:
    """Return compact browser metaprofiles without returning the profile read pool.

    The browser's default metaprofile tracks are layer-backed (nuc, TF, FIRE,
    custom MA layers). Sending those profiles directly avoids shipping hundreds
    of extra full read payloads just so the frontend can recompute arrays.
    """
    requested_layers = []
    seen = set()
    for layer in layers or []:
        normalized = _normalized_profile_layer(str(layer))
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        requested_layers.append(normalized)

    resolution = max(1, min(int(max_bins or 500), int(region_width or 1)))
    bin_size = region_width / resolution if region_width > 0 else 1.0
    coverage_diff = np.zeros(resolution + 1, dtype=np.float32)
    profile_defs: dict[str, tuple[Optional[str], int, int]] = {}
    if include_legacy_profiles:
        profile_defs["__nucleosome__"] = (None, 90, 100000)
        profile_defs["__subnuc__"] = (None, 10, 89)

    available_layers = set()
    for read in reads:
        layer_payload = read.get("layers") or {}
        if isinstance(layer_payload, dict):
            available_layers.update(layer_payload.keys())
        if read.get("fire"):
            available_layers.add("fire")
    if "msp" in available_layers:
        available_layers.add("fire")

    for layer in requested_layers:
        source_layer: Optional[str] = layer
        min_size = 1
        max_size = 100000

        if layer == "nuc":
            if "nuc" not in available_layers:
                source_layer = "footprint" if "footprint" in available_layers else None
                if source_layer is None:
                    min_size = 90
        elif layer == "footprint":
            if "footprint" not in available_layers:
                source_layer = "nuc" if "nuc" in available_layers else None
        elif layer == "tf":
            if "tf" not in available_layers:
                source_layer = None
                max_size = 89
        elif layer == "fire":
            source_layer = "fire"
        elif layer not in available_layers:
            continue

        profile_defs[layer] = (source_layer, min_size, max_size)

    cov_starts = []
    cov_ends = []
    cov_reads = []
    profile_points = {
        name: ([], [], [], [])
        for name in profile_defs
    }
    for read_index, read in enumerate(reads):
        primary_intervals = read.get("intervals") or []
        if not primary_intervals:
            continue

        # The read's coverage spans every layer and FIRE interval it carries, whichever profiles were asked for (as in
        # ReadTrack and the headless engine): an MSP past the last footprint, with terminal gaps hidden, must not add
        # signal without coverage, and the denominator must not depend on the requested sources. The body spans
        # (live-lift connectors stay holes) widen at the read's outer ends.
        body_spans = [[int(a), int(b)] for a, b in read_body_spans(read)]
        if body_spans:
            lo, hi = body_spans[0][0], body_spans[-1][1]
            for layer_data in (read.get("layers") or {}).values():
                if not isinstance(layer_data, dict):
                    continue
                # Bounds of the intervals as they are now (not the cached index, which keys on identity and length).
                called = [interval for interval in layer_data.get("intervals") or ()
                          if len(interval) >= 3 and int(interval[2]) > 0]
                if called:
                    lo = min(lo, min(int(interval[0]) for interval in called))
                    hi = max(hi, max(int(interval[1]) for interval in called))
            for interval in read.get("fire") or ():
                if len(interval) >= 2:
                    lo = min(lo, int(interval[0]))
                    hi = max(hi, int(interval[1]))
            body_spans[0][0] = min(body_spans[0][0], lo)
            body_spans[-1][1] = max(body_spans[-1][1], hi)
        for a, b in body_spans:
            cov_starts.append(a - coordinate_offset)
            cov_ends.append(b - coordinate_offset)
            cov_reads.append(read_index)

        view_start = coordinate_offset
        view_end = coordinate_offset + region_width
        for name, (source_layer, _min_size, _max_size) in profile_defs.items():
            if source_layer is None:
                profile_intervals = _visible_intervals_from_container(read, view_start, view_end)
            else:
                layer_payload = _layer_payload(read, source_layer)
                if layer_payload is not None:
                    profile_intervals = _visible_intervals_from_container(layer_payload, view_start, view_end)
                else:
                    profile_intervals = get_layer_intervals(read, source_layer)
            starts_out, ends_out, sizes_out, reads_out = profile_points[name]
            # Bulk extends (one pass per column) instead of four appends per interval.
            kept = [interval for interval in profile_intervals if len(interval) >= 2]
            if not kept:
                continue
            starts_out.extend([int(interval[0]) - coordinate_offset for interval in kept])
            ends_out.extend([int(interval[1]) - coordinate_offset for interval in kept])
            sizes_out.extend([int(interval[2]) if len(interval) >= 3 else int(interval[1]) - int(interval[0])
                              for interval in kept])
            reads_out.extend([read_index] * len(kept))

    if cov_starts:
        starts = np.clip(np.array(cov_starts, dtype=np.float64), 0, region_width)
        ends = np.clip(np.array(cov_ends, dtype=np.float64), 0, region_width)
        valid = ends > starts
        if np.any(valid):
            start_bins = np.clip((starts[valid] / bin_size).astype(np.intp), 0, resolution - 1)
            # Half-open [s, e): the last bin is the one before ceil(e / bin), as ReadTrack and the headless engine
            # bin (also when bins are fractional bases wide).
            end_bins = np.clip(np.ceil(ends[valid] / bin_size).astype(np.intp) - 1, 0, resolution - 1)
            # A read's body spans count it once per bin (two spans meeting inside a bin).
            read_ids = np.array(cov_reads, dtype=np.intp)[valid]
            coverage_diff = _read_union_bin_diff(read_ids, start_bins, end_bins, resolution)

    profile_diffs = {}
    for name, (_source_layer, min_size, max_size) in profile_defs.items():
        all_starts, all_ends, all_sizes, all_reads = profile_points[name]
        diff = np.zeros(resolution + 1, dtype=np.float32)
        if all_starts:
            starts = np.clip(np.array(all_starts, dtype=np.float64), 0, region_width)
            ends = np.clip(np.array(all_ends, dtype=np.float64), 0, region_width)
            sizes = np.array(all_sizes, dtype=np.intp)
            valid = (
                (ends > starts)
                & (sizes > 0)
                & (sizes >= min_size)
                & (sizes <= max_size)
            )
            if np.any(valid):
                start_bins = np.clip((starts[valid] / bin_size).astype(np.intp), 0, resolution - 1)
                end_bins = np.clip(np.ceil(ends[valid] / bin_size).astype(np.intp) - 1, 0, resolution - 1)
                read_ids = np.array(all_reads, dtype=np.intp)[valid]
                diff = _read_union_bin_diff(read_ids, start_bins, end_bins, resolution)
        profile_diffs[name] = diff

    coverage = np.cumsum(coverage_diff[:resolution])
    coverage[coverage == 0] = 1
    profiles = {
        name: _profile_values_for_json(np.cumsum(diff[:resolution]) / coverage)
        for name, diff in profile_diffs.items()
    }

    layer_profiles = {
        name: values
        for name, values in profiles.items()
        if not name.startswith("__")
    }
    if "footprint" in layer_profiles and "nuc" not in layer_profiles:
        layer_profiles["nuc"] = layer_profiles["footprint"]

    return {
        "nucleosome_profile": profiles.get("__nucleosome__", layer_profiles.get("nuc", [])),
        "subnuc_profile": profiles.get("__subnuc__", []),
        "layers": layer_profiles,
    }


def compute_rule_metric(
    read: dict,
    region_start: int,
    rule: dict,
    gene_regions: list,
    peak_regions: list,
    layer: Optional[str] = None,
    gene_regions_by_key: Optional[dict] = None,
    scope_windows: Optional[list] = None,
) -> int:
    """Count intervals matching a colormap rule for a single compact read."""
    size_min = rule.get("size_min", 0)
    size_max = rule.get("size_max", None)
    conditions = rule.get("conditions", [])

    def regions_for_gene_condition(cond: dict) -> list:
        if not gene_regions_by_key:
            return gene_regions
        gene_id = cond.get("geneId") or cond.get("gene_id")
        gene_name = cond.get("geneName") or cond.get("gene_name")
        id_regions = gene_regions_by_key.get(f"id:{gene_id}", []) if gene_id else []
        name_regions = gene_regions_by_key.get(f"name:{str(gene_name).lower()}", []) if gene_name else []
        if gene_id:
            return id_regions or name_regions
        if gene_name:
            return name_regions
        return gene_regions

    gates = rule.get("quality_gates") or rule.get("qualityGates") or []
    # A labeling rule's nucleosome conditions read each item's nucsz mark (an item without one fails them).
    nuc_conditions = nuc_rule_conditions(rule)
    nuc_index = nuc_size_index(read) if nuc_conditions is not None else None
    count = 0
    for int_start, int_end, size, qualities, layer_name in _rule_interval_entries(
            read, layer, bool(gates) or nuc_conditions is not None):
        if size <= 0:
            continue

        if size < size_min:
            continue
        if size_max is not None and size > size_max:
            continue
        # The labeling rule's quality gates, as the browser applies them (a
        # missing quality dimension fails the gate).
        if gates and not _quality_gates_pass(rule, qualities):
            continue
        if not nuc_item_matches(nuc_conditions, nuc_index, layer_name, int_start, int_end, size):
            continue

        abs_midpoint = region_start + (int_start + int_end) // 2
        if scope_windows and not midpoint_in_regions(abs_midpoint, scope_windows):
            continue

        pass_all = True
        for cond in conditions:
            target = cond.get("target", "")
            negate = cond.get("negate", False)
            if target == "gene":
                in_region = midpoint_in_regions(abs_midpoint, regions_for_gene_condition(cond))
                if negate:
                    in_region = not in_region
                if not in_region:
                    pass_all = False
                    break
            elif target == "peak":
                in_region = midpoint_in_regions(abs_midpoint, peak_regions or [])
                if negate:
                    in_region = not in_region
                if not in_region:
                    pass_all = False
                    break

        if pass_all:
            count += 1

    return count


def _rule_interval_entries(read: dict, layer: Optional[str], with_qualities: bool):
    """(start, end, size, qualities, layer name) for each interval a rule metric counts (layer name None: primary
    footprints); the qualities and each interval's own layer only when a rule has gates or nucleosome conditions
    to check."""
    if not with_qualities:
        for interval in get_layer_intervals(read, layer):
            yield interval[0], interval[1], interval[2], {}, layer
        return
    from services.clustering_features import _interval_quality_map, _iter_layer_interval_entries
    if layer == "all_fp":
        seen = set()
        non_fp_layers = NON_FOOTPRINT_LAYERS
        for layer_name, layer_data in (read.get("layers") or {}).items():
            if layer_name in non_fp_layers:
                continue
            for idx, interval in enumerate((layer_data or {}).get("intervals") or []):
                if len(interval) < 3:
                    continue
                key = (interval[0], interval[1], interval[2])
                if key in seen:
                    continue
                seen.add(key)
                yield interval[0], interval[1], interval[2], _interval_quality_map(layer_data, idx), layer_name
        return
    for int_start, int_end, size, layer_name, qualities in _iter_layer_interval_entries(read, layer):
        yield int_start, int_end, size, qualities, layer_name


def rule_layer_request(rule: Optional[dict], include_layers: bool,
                       requested_layers: Optional[list[str]]) -> tuple[bool, Optional[list[str]]]:
    """(include_layers, requested_layers) for a rule metric: a rule with nucleosome conditions also needs the nucsz
    marks (loaded with their bytes: AnalysisReadQuery keeps layer qualities by default). Other rules unchanged."""
    if nuc_rule_conditions(rule) is None:
        return include_layers, requested_layers
    if requested_layers is None:
        # Every layer already (nucsz included), or none yet: just the marks.
        return True, (None if include_layers else ["nucsz"])
    return True, list(requested_layers) + ([] if "nucsz" in requested_layers else ["nucsz"])


def _quality_gates_pass(rule: dict, qualities: dict) -> bool:
    from services.clustering_features import _quality_gates_pass as gates_pass
    return gates_pass(rule, qualities)


def compute_fp_metrics(
    read: dict,
    region_start: int,
    scope_windows: Optional[list] = None,
    layer: Optional[str] = None,
) -> tuple[int, int, int]:
    """Compute footprint count, footprint bases, and total bases for a read."""
    fp_count = 0
    fp_size_sum = 0
    total_size_sum = 0

    for interval in get_layer_intervals(read, layer):
        int_start, int_end, size = interval[0], interval[1], interval[2]
        abs_size = abs(size)

        if scope_windows:
            abs_midpoint = region_start + (int_start + int_end) // 2
            if not midpoint_in_regions(abs_midpoint, scope_windows):
                continue

        total_size_sum += abs_size
        if size > 0:
            fp_count += 1
            fp_size_sum += size

    return fp_count, fp_size_sum, total_size_sum
