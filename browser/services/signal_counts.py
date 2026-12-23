"""Counts of alignment signal evidence, before display sampling and call filters."""
from __future__ import annotations

import os
from contextlib import nullcontext

from services.bam_tags import bam_consensus_contracts, bam_ma_group_frame, footprint_call_check, footprint_call_summary
from services.signal_evidence import record_signal, signal_header, signal_keeps, signal_filter_key


def _unmaterialized_pool_signal_counts(
    state,
    dataset,
    chrom: str,
    start: int,
    end: int,
    *,
    include_duplicates: bool,
    include_qcfail: bool,
    spanning: bool,
    min_footprints: int,
    extents_cap: int,
):
    """Return exact signal_counts for an unmaterialized read-pool dataset without triggering BAM build.

    Returns None if parity cannot be guaranteed from the warm source broad cache (falling back to
    normal materialized scanning).
    """
    import time
    from services.bam_handles import get_bam_handle
    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.packed_reads import PackedReads
    from services.read_policy import ReadPolicy
    from services.read_pools import get_pool_record, pool_chrom_windows, source_cache_matches_pool
    from services.signal_evidence import given_max_terminal_gap
    from services.working_sets import find_broad_cache_entry, read_load_token

    rec = get_pool_record(state, dataset.id)
    if rec is None:
        return None
    chrom_wins = pool_chrom_windows(rec.windows, chrom)
    empty_counts = dict(
        total=0, kept=0, hidden=0, background=0, detectable=0, unclassified=0,
        unscored=0, unknown=0, structure_scored=0, duplicate_hidden=0, qcfail_hidden=0, chimera_hidden=0,
        uncalled=0, few_footprints=0, uncalled_extents=[], provenance=[], scope="alignments_before_call_filters",
    )
    if not chrom_wins:
        return empty_counts
    if (
        len(rec.admissions) != 1
        or not rec.exact_qname_only
        or not source_cache_matches_pool(state, rec)
        or getattr(dataset, "has_signal_tags", False)
        or any(signal_filter_key(state))
        or include_duplicates
        or include_qcfail
    ):
        return None
    src_pol = rec.source_policy or {}
    if (
        not src_pol.get("hide_uncalled", True)
        or src_pol.get("include_duplicates", False)
        or src_pol.get("include_qcfail", False)
        or int(min_footprints) > int(src_pol.get("min_footprints", 0))
    ):
        return None
    cur_policy = ReadPolicy.capture(state)
    if cur_policy.as_dict() != src_pol:
        return None
    if cur_policy.max_terminal_gap > 0 and given_max_terminal_gap() != cur_policy.max_terminal_gap:
        return None
    if len(rec.source_paths) != 1:
        return None
    bam = get_bam_handle(rec.source_paths[0])
    if bam is None or signal_header(bam.header):
        return None
    src_id = rec.metadata.get("source_dataset_id")
    if not src_id:
        return None
    src_token = read_load_token(state, chrom, short_terminal_footprint_bp_for(state), sample_level=0)
    pool_span_start, pool_span_end = chrom_wins[0][0], chrom_wins[-1][1]
    lookup_spans = [(pool_span_start, pool_span_end)]
    if any(w_lo <= start and w_hi >= end for w_lo, w_hi in chrom_wins) and (start, end) != (pool_span_start, pool_span_end):
        lookup_spans.append((start, end))
    src_reads, src_key = None, None
    for l_start, l_end in lookup_spans:
        src_reads, src_key = find_broad_cache_entry(
            state,
            src_id,
            chrom,
            l_start,
            l_end,
            False,
            (),
            time.time(),
            include_layer_qualities=False,
            infer_legacy_layers=bool(getattr(state, "infer_legacy_layers", True)),
            legacy_nuc_min_size=int(getattr(state, "legacy_nuc_min_size", 90)),
            min_footprints=int(cur_policy.min_footprints or 0),
            load_token=src_token,
            hide_uncalled=bool(cur_policy.hide_uncalled),
        )
        if src_reads is not None and src_key is not None:
            break
    if src_reads is None or src_key is None:
        return None

    members = rec.members

    def _overlaps_pool(abs_lo: int, abs_hi: int) -> bool:
        for w_lo, w_hi in chrom_wins:
            if abs_lo < w_hi and abs_hi > w_lo:
                return True
        return False

    matched = 0
    if isinstance(src_reads, PackedReads):
        display_index = getattr(src_reads, "_display_index", None)
        # Never assume absence of signal tags from the 50-read header probe: verify zero reads
        # in the cached broad payload carried any sparse bg/me/db signal annotation.
        if display_index is None or getattr(display_index, "has_signal_annotations", True):
            return None
        meta_list = display_index.metadata
        if len(meta_list) != len(src_reads):
            return None
        for meta in meta_list:
            qname = meta.get("id", "")
            if qname not in members:
                continue
            rs = meta.get("reference_start")
            re_ = meta.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                return None
            if re_ <= start or rs >= end or not _overlaps_pool(rs, re_):
                continue
            if spanning and not (rs <= start and re_ >= end):
                continue
            matched += 1
    else:
        for r in src_reads:
            if "signal" in r:
                return None
            if r.get("id", "") not in members:
                continue
            rs, re_ = r.get("reference_start"), r.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                return None
            if re_ <= start or rs >= end or not _overlaps_pool(rs, re_):
                continue
            if spanning and not (rs <= start and re_ >= end):
                continue
            matched += 1

    out = dict(empty_counts)
    out["total"] = matched
    out["kept"] = matched
    out["unknown"] = matched
    return out


def signal_counts(state, dataset_id, chrom, start, end, *, include_duplicates=False, include_qcfail=False, spanning=False,
                  min_footprints=0, extents_cap=0):
    """``uncalled``: shown reads without footprint calls; ``few_footprints``: shown called
    reads with fewer footprint calls than ``min_footprints``. ``uncalled_extents``: with
    ``extents_cap``, the uncalled reads' alignment extents, at most that many (None past
    it; never more are held); without it, none are built."""
    min_footprints = max(0, int(min_footprints or 0))
    extents_cap = max(0, int(extents_cap or 0))
    from services.background_work import dataset_identity, checkpoint, ResultCache
    from services import bam_handles
    from services.bam_handles import get_bam_handle, transient_bam_handle
    from services.plasmid_reconcile import contig_links
    from services.read_bam_subset import _query_windows
    from utils.chrom import resolve_reference_name

    dataset = state.get_dataset(dataset_id)
    if dataset is None or dataset.data_type != "bam":
        return None
    if getattr(dataset, "is_unmaterialized_pool", None) and dataset.is_unmaterialized_pool():
        fast = _unmaterialized_pool_signal_counts(
            state,
            dataset,
            chrom,
            start,
            end,
            include_duplicates=include_duplicates,
            include_qcfail=include_qcfail,
            spanning=spanning,
            min_footprints=min_footprints,
            extents_cap=extents_cap,
        )
        if fast is not None:
            return fast
    if not getattr(dataset, "paths", None):
        return None
    links = contig_links(state, dataset_id=dataset_id)
    key = (dataset_identity(state, [dataset_id]), chrom, start, end, include_duplicates, include_qcfail,
           spanning, signal_filter_key(state), tuple(sorted(links.items())), min_footprints, extents_cap)
    cache = getattr(state, "_signal_counts_cache", None)
    if cache is None:
        cache = state._signal_counts_cache = ResultCache(max_entries=64)
    cached = cache.get(key, None)
    if cached is not None:
        return cached
    counts = dict(total=0, kept=0, hidden=0, background=0, detectable=0, unclassified=0,
                  unscored=0, unknown=0, structure_scored=0, duplicate_hidden=0, qcfail_hidden=0, chimera_hidden=0,
                  uncalled=0, few_footprints=0, uncalled_extents=[])
    windows = _query_windows(state, chrom, start, end)
    provenance = []
    bam_threads = int(getattr(state, "performance", {}).get("bam_threads", 1) or 1)
    can_transient = bam_threads > 1 and getattr(bam_handles.get_bam_handle, "__module__", "") == "services.bam_handles"
    no_signal_filters = not any(signal_filter_key(state))
    for path in dataset.paths:
        from services.signal_windows import find_signal_source, find_signal_window
        source = find_signal_source(path)
        if source is not None and not (spanning and len(windows) != 1):
            reference = resolve_reference_name(chrom, source["references"], links=links)
            cached_windows = [find_signal_window(path, reference, lo, hi) for lo, hi in windows]
            if reference is not None and all(window is not None for window in cached_windows):
                if source["header"]:
                    provenance.append(source["header"])
                for index, ((lo, hi), window) in enumerate(zip(windows, cached_windows)):
                    values = window.counts(lo, hi, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                        spanning=spanning, previous=windows[:index], min_footprints=min_footprints, extents_cap=extents_cap)
                    _add(counts, values, extents_cap)
                continue
        use_transient = can_transient and isinstance(path, str) and os.path.isfile(path)
        scope = transient_bam_handle(path, threads=bam_threads) if use_transient else nullcontext(get_bam_handle(path))
        with scope as bam:
            if bam is None:
                continue
            header = signal_header(bam.header)
            if header:
                provenance.append(header)
            legacy_frame = _legacy_frame(path, bam)
            ma_frame = bam_ma_group_frame(bam.header)
            family_contracts = bam_consensus_contracts(bam.header)
            from services.graph_lift import lift_hidden_predicate
            lift_hidden = lift_hidden_predicate(bam.header)
            reference = resolve_reference_name(chrom, bam.references, links=links)
            if reference is None:
                continue
            for index, (lo, hi) in enumerate(windows):
                cached_window = find_signal_window(path, reference, lo, hi)
                if cached_window is not None and not (spanning and len(windows) != 1):
                    # Circular views retain the scan path's physical-record
                    # deduplication between reference segments.
                    values = cached_window.counts(lo, hi, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                        spanning=spanning, previous=windows[:index], min_footprints=min_footprints, extents_cap=extents_cap)
                    _add(counts, values, extents_cap)
                    continue
                prev_windows = windows[:index]
                records = bam.fetch(reference, lo, hi)
                try:
                    for read in records:
                        flag = getattr(read, "flag", None)
                        if flag is not None:
                            if flag & (4 | 256 | 2048):
                                continue
                            is_dup = bool(flag & 0x400)
                            is_qcfail = bool(flag & 0x200)
                        else:
                            if read.is_unmapped or read.is_secondary or read.is_supplementary:
                                continue
                            is_dup = bool(getattr(read, "is_duplicate", False))
                            is_qcfail = bool(getattr(read, "is_qcfail", False))
                        if lift_hidden is not None and lift_hidden(read):
                            continue
                        if spanning and (read.reference_start > start or read.reference_end < end):
                            continue
                        if prev_windows and any(read.reference_start < b and read.reference_end > a for a, b in prev_windows):
                            continue
                        if is_dup and not include_duplicates:
                            counts["duplicate_hidden"] += 1
                        if is_qcfail and not include_qcfail:
                            counts["qcfail_hidden"] += 1
                            counts["chimera_hidden"] += bool(callable(getattr(read, "has_tag", None)) and read.has_tag("xc") and read.get_tag("xc") == "strand_swap")
                        if (is_dup and not include_duplicates) or (is_qcfail and not include_qcfail):
                            continue
                        has_tag = getattr(read, "has_tag", None)
                        if (not header and no_signal_filters and callable(has_tag)
                                and not (has_tag("bg") or has_tag("me") or has_tag("db"))):
                            counts["total"] += 1
                            counts["unknown"] += 1
                            counts["kept"] += 1
                            keeps = True
                        else:
                            evidence = record_signal(read, header)
                            counts["total"] += 1
                            counts[evidence["status"]] += 1
                            keeps = signal_keeps(evidence)
                            counts["kept" if keeps else "hidden"] += 1
                            counts["structure_scored"] += evidence["structure"]["status"] != "unscored"
                        # Shown reads without footprint calls (bam_tags.read_has_footprint_calls).
                        if keeps:
                            if is_qcfail:
                                called, few = True, False
                                if min_footprints > 0:
                                    _c, fp_calls = footprint_call_summary(read, legacy_frame, ma_frame=ma_frame, family_contracts=family_contracts)
                                    few = fp_calls < min_footprints
                            else:
                                called, few = footprint_call_check(
                                    read, min_footprints, legacy_frame,
                                    ma_frame=ma_frame, family_contracts=family_contracts,
                                )
                            counts["uncalled"] += not called
                            if not called and extents_cap and counts["uncalled_extents"] is not None:
                                if len(counts["uncalled_extents"]) >= extents_cap:
                                    counts["uncalled_extents"] = None  # past the cap: stop holding them
                                else:
                                    counts["uncalled_extents"].append([read.reference_start, read.reference_end])
                            counts["few_footprints"] += bool(called and few)
                        if not counts["total"] & 255:
                            checkpoint()
                finally:
                    records = None
    result = {**counts, "provenance": provenance, "scope": "alignments_before_call_filters"}
    cache.put(key, result)
    return result


def _add(counts, values, extents_cap):
    for name, value in values.items():
        if name == "uncalled_extents":
            have = counts.get(name)
            joined = None if have is None or value is None else have + value
            counts[name] = None if joined is not None and extents_cap and len(joined) > extents_cap else joined
        else:
            counts[name] += value


def _legacy_frame(path, bam):
    """The file's legacy-tag frame, as the read loader decides it (cached per file)."""
    try:
        from services.legacy_frame import bam_legacy_frame_for
        return bam_legacy_frame_for(path, bam.header)
    except Exception:
        return (False, False)


# Uncalled reads whose extents a payload carries for exact counts in a reused sub-view.
MAX_REUSE_EXTENTS = 20_000


def attach_signal_counts(payload, state, dataset_id, chrom, start, end, *, hide_uncalled=True, min_footprints=0, **options):
    """``signal_counts`` on a read payload, with the reads Min footprints hid from this view
    by reason: ``uncalled_hidden`` (no footprint calls: hidden at every threshold, unless
    "All reads, including uncalled") and ``min_footprints_hidden`` (fewer calls than
    ``min_footprints``; uncalled ones count here only when they are not hidden as uncalled)."""
    min_footprints = max(0, int(min_footprints or 0))
    # Extents only for what the client can reuse: views loaded without a threshold, uncalled hidden.
    want_extents = bool(hide_uncalled) and min_footprints == 0
    counts = signal_counts(state, dataset_id, chrom, start, end, min_footprints=min_footprints,
                           extents_cap=MAX_REUSE_EXTENTS if want_extents else 0, **options)
    if counts is not None:
        uncalled = int(counts.get("uncalled", 0))
        extents = counts.get("uncalled_extents")
        counts = {key: value for key, value in counts.items() if key != "uncalled_extents"}
        counts.update(uncalled_hidden=uncalled if hide_uncalled else 0, min_footprints=min_footprints,
                      min_footprints_hidden=int(counts.get("few_footprints", 0))
                      + (uncalled if (not hide_uncalled and min_footprints > 0) else 0))
        # Reads Min footprints hid are hidden at load time: a view inside this one can reuse
        # its reads (the client only reuses views loaded without a threshold). With the
        # uncalled ones' alignment extents it counts its own hidden reads exactly.
        reuse_extents = want_extents and extents is not None and 0 < len(extents) <= MAX_REUSE_EXTENTS
        if reuse_extents:
            counts["uncalled_extents"] = extents
        payload["signal_counts"] = counts
        # Hidden alignment extents are not in the client molecule cache. A
        # containing cohort cannot provide exact counts at another locus.
        if (counts["qcfail_hidden"] or counts["duplicate_hidden"]
                or (counts["uncalled_hidden"] and min_footprints == 0 and not reuse_extents)
                or counts["total"] != counts["unknown"] or any(signal_filter_key(state))):
            payload["_region_reuse_safe"] = False
    return payload


# The browser's default Min footprints (frontend stores/uiSlice.ts DEFAULT_MIN_FOOTPRINTS; data/figure_defaults.json
# "minFootprints"; browser_client.DEFAULT_MIN_FOOTPRINTS). A drift test keeps them equal.
DEFAULT_MIN_FOOTPRINTS = 5


def min_footprints_hidden_summary(state, chrom, start, end, dataset_ids, *, min_footprints=DEFAULT_MIN_FOOTPRINTS,
                                  include_duplicates=False, include_qcfail=False, spanning=False):
    """What Min footprints hides in a region, per dataset and in all: the counts the toolbar's Filter group shows
    ("Min footprints 5 (default) · 29 of 3,202 hidden"), from the same signal counts the read track gets.

    ``min_footprints`` -1 is "All reads, including uncalled" (nothing hidden). ``reads`` is the reads the filter
    could hide (after duplicates, QC-fail and signal filters); ``hidden`` = ``uncalled_hidden`` +
    ``few_footprints_hidden``. A dataset without counts (not a BAM) is listed with ``counted: False``."""
    min_footprints = int(DEFAULT_MIN_FOOTPRINTS if min_footprints is None else min_footprints)
    hide_uncalled = min_footprints != -1
    threshold = max(0, min_footprints)
    datasets = {}
    totals = dict(reads=0, hidden=0, uncalled_hidden=0, few_footprints_hidden=0)
    for dataset_id in dataset_ids:
        dataset = state.get_dataset(dataset_id)
        if dataset is None:
            datasets[dataset_id] = {"counted": False, "reason": "not loaded"}
            continue
        applied = threshold if getattr(dataset, "available_layers", {}).get("footprint", True) else 0
        payload = {}
        attach_signal_counts(payload, state, dataset_id, chrom, int(start), int(end), hide_uncalled=hide_uncalled,
                             min_footprints=applied, include_duplicates=bool(include_duplicates),
                             include_qcfail=bool(include_qcfail), spanning=bool(spanning))
        counts = payload.get("signal_counts")
        if counts is None:
            datasets[dataset_id] = {"counted": False, "reason": "no per-read counts for this data type"}
            continue
        row = dict(counted=True, reads=int(counts.get("kept", counts.get("total", 0))),
                   uncalled_hidden=int(counts.get("uncalled_hidden", 0)),
                   few_footprints_hidden=int(counts.get("min_footprints_hidden", 0)), min_footprints=applied)
        row["hidden"] = row["uncalled_hidden"] + row["few_footprints_hidden"]
        datasets[dataset_id] = row
        for key in totals:
            totals[key] += row[key]
    return {
        "chrom": chrom, "start": int(start), "end": int(end),
        "min_footprints": min_footprints, "default_min_footprints": DEFAULT_MIN_FOOTPRINTS,
        "is_default": min_footprints == DEFAULT_MIN_FOOTPRINTS, "hides_uncalled": hide_uncalled,
        "reads": totals["reads"], "hidden_reads": totals["hidden"],
        "uncalled_hidden": totals["uncalled_hidden"], "few_footprints_hidden": totals["few_footprints_hidden"],
        "datasets": datasets,
    }
