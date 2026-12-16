"""Binned read coverage helpers."""
from __future__ import annotations

import math
import time
import traceback
from typing import Iterable, Optional

from services.circular_genome import bam_wrap_length, merged_spans, wrap_passes
from services.diagnostics import env_flag_enabled, log_if_enabled
from utils.chrom import get_chrom_variants, resolve_reference_name

READ_COVERAGE_DIAGNOSTICS_ENV = "FIBERBROWSER_COVERAGE_DIAGNOSTICS"


def coverage_diagnostics_enabled() -> bool:
    return env_flag_enabled(READ_COVERAGE_DIAGNOSTICS_ENV)


def log_coverage_diagnostic(message: str) -> None:
    log_if_enabled(READ_COVERAGE_DIAGNOSTICS_ENV, message)


def _add_interval_coverage(
    diff: list[int],
    *,
    region_start: int,
    bin_size: float,
    bins: int,
    interval_start: int,
    interval_end: int,
) -> None:
    """Add one read/entry interval to binned coverage using a difference array.

    Intervals are half-open: a read ending exactly on a bin edge does not
    reach the next bin (two abutting reads are depth 1 at the join, not 2).
    """
    bin_range = _interval_bin_range(
        region_start=region_start, bin_size=bin_size, bins=bins,
        interval_start=interval_start, interval_end=interval_end)
    if bin_range is None:
        return
    diff[bin_range[0]] += 1
    diff[bin_range[1]] -= 1


def _interval_bin_range(
    *,
    region_start: int,
    bin_size: float,
    bins: int,
    interval_start: int,
    interval_end: int,
) -> Optional[tuple[int, int]]:
    """The bins ``[lo, hi)`` a half-open interval touches, or None."""
    if interval_end <= interval_start or bins <= 0:
        return None
    b0 = int((interval_start - region_start) / bin_size)
    b1 = min(math.ceil((interval_end - region_start) / bin_size), bins)
    lo = max(0, b0)
    hi = max(lo, b1)
    if hi <= lo:
        return None
    return lo, hi


def _add_record_coverage(
    diff: list[int],
    pieces: Iterable,
    *,
    region_start: int,
    bin_size: float,
    bins: int,
) -> None:
    """Add one record, given as possibly disjoint pieces, once to every bin it
    touches: separate pieces of it in the same bin (a wrapped record's head
    and tail, pieces either side of a seam) count once there."""
    bin_ranges = []
    for piece_start, piece_end in pieces:
        bin_range = _interval_bin_range(
            region_start=region_start, bin_size=bin_size, bins=bins,
            interval_start=piece_start, interval_end=piece_end)
        if bin_range is not None:
            bin_ranges.append(bin_range)
    for lo, hi in merged_spans(bin_ranges):
        diff[lo] += 1
        diff[hi] -= 1


def compute_binned_read_coverage(
    datasets: Iterable,
    chrom: str,
    start: int,
    end: int,
    bins: int,
    bam_handle_getter,
    bigbed_handle_getter,
    query_segments: Optional[Iterable[tuple[int, int, int]]] = None,
    circular: bool = False,
    contig_links: Optional[dict] = None,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    hide_uncalled: bool = False,
    max_terminal_gap: Optional[int] = None,
) -> dict:
    """Compute binned read counts for BAM and BigBed datasets.

    `start`/`end` define the logical viewport.  For circular chromosomes,
    callers may pass linear reference query segments as
    `(ref_start, ref_end, coord_shift)`, where `ref + coord_shift` maps back
    onto the logical viewport coordinate system.

    On a circular contig (``@SQ TP:circular``, or ``circular=True``) a BAM
    record whose alignment runs past the contig end also covers the first
    bases (its wrapped tail).  Each record counts once per bin: its pieces
    (head, tail, pieces either side of a wrapped view's seam) are joined as
    bin ranges before counting.

    ``contig_links``: ``{dataset id: its plasmid links}`` in the caller's
    workspace (``services.plasmid_reconcile.contig_links``).

    Duplicate-flagged molecules (BAM 0x400, BigBed ``isDuplicate``) count only
    with ``include_duplicates``: the reads the read panel shows (the loaders'
    rule), as samtools depth and IGV count by default.  In a wrapped view, a
    BigBed molecule's rows sharing a name (pieces either side of the seam) are
    one molecule, as the read panel merges them, and count once per bin.

    ``hide_uncalled``: BAM records without footprint calls
    (``bam_tags.read_has_footprint_calls``) don't count, as the read panel hides them. A BAM record also counts only
    under the request's Min footprints threshold at its Min footprint quality (``record_passes_call_rule``), and
    under Spanning reads only only when it spans the view (a plain linear view; a circular or segmented view counts
    every overlapping record, as before) (audit 63 B-M9).

    ``max_terminal_gap``: Hide terminal gaps' Max gap (bp; 0: off; None: the request's, off outside a request). A
    BAM record the read panel hides for a terminal gap does not count (signal_bam_input.terminal_gap_rejected, the
    read loader's own decision; coordinator, 14 Dec).
    """
    from services.signal_evidence import request_spanning
    spanning = request_spanning() and not query_segments and not circular
    region_size = end - start
    if bins <= 0 or region_size <= 0:
        return {"coverage": [], "max": 0, "warnings": ["invalid coverage region"]}
    bin_size = region_size / bins
    coverage_diff = [0] * (bins + 1)
    warnings = []
    segments = list(query_segments) if query_segments is not None else [(start, end, 0)]
    if max_terminal_gap is None:
        from services.signal_evidence import given_max_terminal_gap
        max_terminal_gap = given_max_terminal_gap()
    gap = max(0, int(max_terminal_gap or 0))

    t0 = time.time()
    total_reads = 0  # molecules counted (the read panel's reads in this window, before its filters)

    for dataset in datasets:
        if dataset.data_type == 'bam':
            for bam_path in dataset.paths:
                bam = bam_handle_getter(bam_path)
                if bam is None:
                    log_coverage_diagnostic(f"  [Coverage] BAM handle is None for {bam_path}")
                    continue

                bam_chrom = resolve_reference_name(
                    chrom, bam.references, links=(contig_links or {}).get(getattr(dataset, "id", None)))
                if bam_chrom is None:
                    msg = f"chrom '{chrom}' not in BAM refs (first 5: {list(bam.references[:5])})"
                    log_coverage_diagnostic(f"  [Coverage] {msg}")
                    warnings.append(msg)
                    continue

                from services.signal_evidence import signal_header, record_keeps_signal
                from services.bam_tags import read_has_footprint_calls, record_passes_call_rule
                try:
                    from services.legacy_frame import bam_legacy_frame_for
                    legacy_frame = bam_legacy_frame_for(bam_path, bam.header)   # this BAM's frame (Codex r8 M1)
                except Exception:
                    legacy_frame = None
                signal_provenance = signal_header(getattr(bam, "header", None))
                from services.graph_lift import lift_hidden_predicate
                lift_hidden = lift_hidden_predicate(getattr(bam, "header", None))
                try:
                    count = 0
                    wrap_length = bam_wrap_length(bam, bam_chrom, flagged_circular=circular)
                    pieces_by_record: dict[tuple, list[list[int]]] = {}
                    # Max gap, decided as it walks the records (signal_bam_input.GapJudge: the screen clears most
                    # without decoding); the records it cannot clear are counted, then taken out if the loader
                    # rejects them.
                    judge = None
                    from services.compact_read_loader import gap_record_key
                    gap_pending: dict[tuple, object] = {}
                    if gap > 0:
                        from services.signal_bam_input import GapJudge
                        from services.signal_evidence import request_min_fp_quality
                        judge = GapJudge(bam_path, bam.header, bam_chrom, gap, request_min_fp_quality())
                    for query_start, query_end, coord_shift in segments:
                        passes = [(0, query_start, query_end)] + [
                            (offset, query_start + offset, query_end + offset)
                            for offset in wrap_passes(query_start, query_end, wrap_length)
                        ]
                        for offset, pass_start, pass_end in passes:
                            found = False
                            # Identical records (exact duplicates) stay apart by
                            # their order, which every pass sees the same.
                            occurrences: dict[tuple, int] = {}
                            gap_gone = frozenset()
                            if judge is not None and judge.screen is None:
                                # No screen here (a remote or circular source, a sampled decode): the loader's
                                # verdicts over the pass, as before.
                                from services.signal_bam_input import terminal_gap_rejected
                                gap_gone = terminal_gap_rejected(bam_path, bam_chrom, max(0, pass_start), pass_end, gap,
                                                                 min_fp_quality=judge.quality)
                            for read in bam.fetch(bam_chrom, pass_start, pass_end):
                                if read.is_unmapped or read.is_secondary or read.is_supplementary:
                                    continue
                                if lift_hidden is not None and lift_hidden(read):
                                    continue
                                if not record_keeps_signal(read, signal_provenance):
                                    continue
                                found = True
                                if (not include_duplicates and getattr(read, "is_duplicate", False)) or (not include_qcfail and getattr(read, "is_qcfail", False)):
                                    continue
                                if hide_uncalled and not getattr(read, "is_qcfail", False) and not read_has_footprint_calls(read):
                                    continue
                                if not record_passes_call_rule(read, bool(hide_uncalled), None, None, legacy_frame):
                                    continue      # Min footprints at Min footprint quality, as the read panel
                                if gap_gone and gap_record_key(read) in gap_gone:
                                    continue      # Hide terminal gaps (Max gap), as the read panel
                                undecided = judge is not None and judge.screen is not None and not judge.clears(read)
                                if spanning and (read.reference_start > start
                                                 or (read.reference_end or read.reference_start) < end):
                                    continue
                                read_start = max(read.reference_start, pass_start)
                                read_end = min(read.reference_end or read.reference_start + 1, pass_end)
                                if offset:
                                    # A record longer than the contig is back at its
                                    # own start here: count that position once.
                                    read_end = min(read_end, read.reference_start + offset)
                                if read_end <= read_start:
                                    continue
                                key = (getattr(read, "query_name", None), read.reference_start,
                                       read.reference_end, bool(getattr(read, "is_reverse", False)))
                                occurrence = occurrences.get(key, 0)
                                occurrences[key] = occurrence + 1
                                key = key + (occurrence,)
                                pieces_by_record.setdefault(key, []).append(
                                    [read_start - offset + coord_shift, read_end - offset + coord_shift])
                                if undecided:
                                    gap_pending.setdefault(key, read)
                            if offset and not found:
                                break
                    if gap_pending:
                        # Hide terminal gaps (Max gap), as the read panel: the loader's verdict on the rest.
                        gone = judge.resolve(gap_pending.values())
                        for key, read in gap_pending.items():
                            if gap_record_key(read) in gone:
                                pieces_by_record.pop(key, None)
                    for pieces in pieces_by_record.values():
                        _add_record_coverage(
                            coverage_diff,
                            pieces,
                            region_start=start,
                            bin_size=bin_size,
                            bins=bins,
                        )
                        count += 1
                    total_reads += count
                    log_coverage_diagnostic(f"  [Coverage] BAM {bam_chrom}:{start}-{end} via {len(segments)} segment(s) -> {count} reads")
                except Exception as e:
                    log_coverage_diagnostic(f"  [Coverage] BAM error ({bam_path}): {e}")

        elif dataset.data_type == 'bigbed':
            from services.signal_evidence import signal_keeps
            if not signal_keeps(None):
                continue
            # Companion files (tf/msp/... of the same molecules) are listed in
            # a grouped dataset's paths too; counting their rows would count
            # each molecule once per file.
            companion_paths = {
                path
                for paths in (getattr(dataset, 'companion_layers', None) or {}).values()
                for path in ([paths] if isinstance(paths, str) else list(paths or []))
            }
            primary_paths = [p for p in dataset.paths if p not in companion_paths] or list(dataset.paths)
            for bb_path in primary_paths:
                bb = bigbed_handle_getter(bb_path)
                if bb is None:
                    log_coverage_diagnostic(f"  [Coverage] BigBed handle is None for {bb_path}")
                    continue

                try:
                    bb_chroms = bb.chroms()
                except Exception as e:
                    log_coverage_diagnostic(f"  [Coverage] bb.chroms() failed for {bb_path}: {e}")
                    continue

                if not bb_chroms:
                    log_coverage_diagnostic(f"  [Coverage] BigBed has empty chroms dict for {bb_path}")
                    continue

                bb_chrom = chrom
                if chrom not in bb_chroms:
                    found = False
                    for variant in get_chrom_variants(chrom):
                        if variant in bb_chroms:
                            bb_chrom = variant
                            found = True
                            break
                    if not found:
                        msg = f"chrom '{chrom}' not in BigBed chroms (available: {list(bb_chroms.keys())[:10]})"
                        log_coverage_diagnostic(f"  [Coverage] {msg}")
                        warnings.append(msg)
                        continue

                bb_chrom_size = bb_chroms.get(bb_chrom, end)
                try:
                    from services.bigbed_detection import bigbed_has_duplicate_field
                    has_duplicate_field = bool(bigbed_has_duplicate_field(bb_path))
                except Exception:
                    has_duplicate_field = False

                try:
                    total_entries = 0
                    pieces_by_name: dict = {}
                    for query_start, query_end, coord_shift in segments:
                        # pyBigWig refuses a window reaching past either contig end.
                        bounded_query_start = max(0, query_start)
                        bounded_query_end = min(query_end, bb_chrom_size)
                        if bounded_query_end <= bounded_query_start:
                            continue
                        entries = bb.entries(bb_chrom, bounded_query_start, bounded_query_end)
                        entry_count = len(entries) if entries else 0
                        total_entries += entry_count
                        log_coverage_diagnostic(f"  [Coverage] BigBed entries({bb_chrom}, {bounded_query_start}, {bounded_query_end}) -> {entry_count} entries")
                        if entries and entry_count > 0:
                            for index, entry in enumerate(entries):
                                fields = (entry[2] if len(entry) > 2 and entry[2] else "").split("\t")
                                if (has_duplicate_field and not include_duplicates
                                        and fields[-1].strip() == "1"):
                                    continue
                                # As the read panel shows them: in a wrapped view, rows
                                # sharing a name are one molecule (its pieces either side
                                # of the seam); otherwise each row is its own.
                                name = (fields[0] if fields[0] and len(segments) > 1
                                        else ("row", query_start, index))
                                pieces_by_name.setdefault(name, []).append([
                                    max(entry[0], bounded_query_start) + coord_shift,
                                    min(entry[1], bounded_query_end) + coord_shift,
                                ])
                    for pieces in pieces_by_name.values():
                        _add_record_coverage(
                            coverage_diff, pieces, region_start=start, bin_size=bin_size, bins=bins)
                    total_reads += len(pieces_by_name)
                    if total_entries == 0:
                        log_coverage_diagnostic(f"  [Coverage] BigBed returned no entries for {bb_chrom}:{start}-{end}")
                except Exception as e:
                    log_coverage_diagnostic(f"  [Coverage] BigBed error ({bb_path}): {e}")
                    if coverage_diagnostics_enabled():
                        traceback.print_exc()
        else:
            log_coverage_diagnostic(f"  [Coverage] Unknown data_type '{dataset.data_type}' for dataset {dataset.id}")

    coverage = [0] * bins
    running = 0
    for idx in range(bins):
        running += coverage_diff[idx]
        coverage[idx] = running

    max_cov = max(coverage) if coverage else 0
    nonzero = sum(1 for value in coverage if value > 0)
    log_coverage_diagnostic(f"  [Coverage] RESULT: {chrom}:{start}-{end} ({bins} bins) -> max={max_cov}, nonzero={nonzero} in {time.time()-t0:.3f}s")

    return {"coverage": coverage, "max": max_cov, "warnings": warnings, "reads": total_reads}
