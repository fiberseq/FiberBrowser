"""A BAM of chosen reads (Export data > Reads > BAM subset).

The records of the named reads that overlap a region, from every file of a
BAM dataset, written to one coordinate-sorted BAM (@HD SO:coordinate) with
the first file's header: its @PG chain extended by a FiberBrowser line, and
the read groups and @PG lines of every file (a read group or program ID
another file uses for another record is renamed, with its records' RG / PG
tags and the @PG PP links that point at it). The files must have the same
references (names and lengths). All other tags are kept as they are.
Secondary and supplementary records of those reads in the region come along;
unmapped ones cannot overlap a region. On a circular contig, a window across
its origin (a logical start below 0 or an end past its length) is fetched on
both sides of the seam.
"""
from __future__ import annotations

import os
from typing import Iterable, Optional

MAX_SUBSET_READS = 200_000


class SubsetError(ValueError):
    """The request can't be served (not a BAM dataset, no reads, mismatched files)."""


def _header_with_pg(data: dict, previous: Optional[str] = None) -> dict:
    """``data`` with a FiberBrowser @PG line after ``previous`` (default: the last @PG)."""
    data = dict(data)
    pgs = list(data.get("PG") or [])
    ids = {pg.get("ID") for pg in pgs}
    pg_id, n = "fiberbrowser-subset", 1
    while pg_id in ids:
        n += 1
        pg_id = f"fiberbrowser-subset.{n}"
    entry = {"ID": pg_id, "PN": "FiberBrowser", "DS": "reads chosen in FiberBrowser (Export data)"}
    if previous is None and pgs:
        previous = pgs[-1].get("ID")
    if previous is not None:
        entry["PP"] = previous
    try:
        from version import __version__ as fb_version  # browser/version.py
        entry["VN"] = str(fb_version)
    except Exception:
        pass
    data["PG"] = pgs + [entry]
    hd = dict(data.get("HD") or {"VN": "1.6"})
    hd["SO"] = "coordinate"
    data["HD"] = hd
    return data


def _references(bam) -> tuple:
    return tuple(zip(bam.references, bam.lengths))


def _merge_read_groups(groups: list, extra: list) -> dict:
    """Add ``extra``'s read groups to ``groups``; returns renames (old ID -> new ID) for that file."""
    by_id = {g.get("ID"): g for g in groups}
    renames = {}
    for group in extra:
        gid = group.get("ID")
        if gid not in by_id:
            groups.append(dict(group))
            by_id[gid] = group
        elif by_id[gid] != group:  # same ID, other sample/library: keep both apart
            n = 2
            while f"{gid}.{n}" in by_id:
                n += 1
            renamed = {**group, "ID": f"{gid}.{n}"}
            groups.append(renamed)
            by_id[renamed["ID"]] = renamed
            renames[gid] = renamed["ID"]
    return renames


def _merge_programs(programs: list, extra: list) -> dict:
    """Add ``extra``'s @PG lines to ``programs``; returns renames (old ID -> new ID) for that file.

    A line identical to one already there (the same tool run, e.g. files split
    from one BAM) is kept once; another line under an ID already taken gets a
    new ID, and that file's PP links follow it (a line whose parent was
    renamed is another line too, wherever the parent is listed).
    """
    by_id = {p.get("ID"): p for p in programs}
    renames: dict = {}

    def rewritten(program: dict) -> dict:
        record = dict(program)
        if record.get("PP") in renames:
            record["PP"] = renames[record["PP"]]
        return record

    changed = True
    while changed:
        changed = False
        for program in extra:
            pid = program.get("ID")
            if pid in renames or pid not in by_id or by_id[pid] == rewritten(program):
                continue
            taken = set(by_id) | set(renames.values())
            n = 2
            while f"{pid}.{n}" in taken:
                n += 1
            renames[pid] = f"{pid}.{n}"
            changed = True
    for program in extra:
        record = rewritten(program)
        record["ID"] = renames.get(record.get("ID"), record.get("ID"))
        if record["ID"] in by_id:  # identical to one already there
            continue
        programs.append(record)
        by_id[record["ID"]] = record
    return renames


def _query_windows(state, chrom: str, start: int, end: int) -> list:
    """The linear windows to fetch: both sides of a circular contig's origin when the window wraps."""
    try:
        from services.circular_genome import circular_query_segments_for_region
        segments = circular_query_segments_for_region(state, chrom, int(start), int(end))
    except Exception:
        segments = None
    if segments:
        return [(max(0, int(lo)), int(hi)) for lo, hi, _shift in segments if hi > lo]
    return [(max(0, int(start)), int(end))]


def write_read_subset_bam(state, dataset_id: str, chrom: str, start: int, end: int,
                          read_ids: Iterable[str], out_path: str,
                          *, contig_links: Optional[dict] = None, source_windows: Optional[list] = None) -> dict:
    """Write the region's records of ``read_ids`` to ``out_path``; returns counts.

    ``source_windows``: a lifted dataset's ``[(source contig, start, end)]`` (its BAM's own coordinates, from the
    lift plan of a target window: ``lifted_source_windows``); its records there are written, on the source assembly."""
    import pysam
    from services.remote_sources.opening import open_alignment_file
    from utils.chrom import resolve_reference_name

    dataset = state.get_dataset(dataset_id)
    if dataset is None:
        raise SubsetError(f"No dataset {dataset_id!r} is open")
    lifted = getattr(dataset, "data_type", None) == "bam_livelift"
    if source_windows is not None and not lifted:
        raise SubsetError(f"{dataset.label} is not a lifted dataset")
    if getattr(dataset, "data_type", None) != "bam" and not (lifted and source_windows is not None):
        raise SubsetError(f"{dataset.label} is not a BAM (a BAM subset needs alignments)")
    wanted = {str(r) for r in read_ids if r}
    if not wanted:
        raise SubsetError("No reads to export")
    if len(wanted) > MAX_SUBSET_READS:
        raise SubsetError(f"{len(wanted):,} reads: at most {MAX_SUBSET_READS:,} at a time")

    header: Optional[dict] = None
    references: Optional[tuple] = None
    read_groups: list = []
    programs: list = []
    chain_end: Optional[str] = None
    records = []
    found: set = set()
    filtered: dict = {}
    hidden_names: set = set()
    # The read track's whole read policy, captured once (Codex r2 H9: spanning, the footprint quality floor with the
    # layer nq rule, the signal filters): record_exclusion decides each record, as Find classes' inputs.
    from services.read_policy import ReadPolicy
    from services.signal_bam_input import record_exclusion, terminal_gap_rejected
    policy = ReadPolicy.capture(state)
    # (contig, windows): the region's, or a lifted dataset's source windows by contig.
    if source_windows is not None:
        by_contig: dict = {}
        for c, lo, hi in source_windows:
            by_contig.setdefault(str(c), []).append((max(0, int(lo)), int(hi)))
        targets = sorted(by_contig.items())
    else:
        targets = [(chrom, _query_windows(state, chrom, start, end))]
    # A lifted dataset: Hide terminal gaps (Max gap) is judged per lifted record (lift/compose), so the names the lifted
    # rows of the target window keep under it decide (coordinator, 14 Dec: lifted exports follow Max gap too).
    lifted_gap_kept = (_lifted_names_kept_by_gap(dataset, chrom, start, end, policy)
                       if source_windows is not None and policy.max_terminal_gap > 0 else None)
    for path in dataset.paths:
        with open_alignment_file(path, "rb") as bam:
            data = bam.header.to_dict()
            from services.signal_evidence import signal_header
            from services.graph_lift import lift_hidden_predicate
            from services.legacy_frame import bam_legacy_frame_for
            signal_provenance = signal_header(data)
            # The read track's read policy on every record of a selected name (audit 63 B-H14): a hidden duplicate,
            # QC-fail, secondary, lift-hidden or too-few-calls record sharing the name of a shown read is not
            # written (another library of a merged dataset can hold one).
            lift_hidden = lift_hidden_predicate(bam.header)
            legacy_frame = bam_legacy_frame_for(path, bam.header)
            if header is None:
                header = data
                references = _references(bam)
                read_groups = [dict(g) for g in (data.get("RG") or [])]
                programs = [dict(p) for p in (data.get("PG") or [])]
                chain_end = programs[-1].get("ID") if programs else None
                renames: dict = {}
                pg_renames: dict = {}
            elif _references(bam) != references:
                raise SubsetError(f"{os.path.basename(str(path))} has other chromosomes (names or lengths) than "
                                  f"{os.path.basename(str(dataset.paths[0]))}: export its datasets separately")
            else:
                renames = _merge_read_groups(read_groups, list(data.get("RG") or []))
                pg_renames = _merge_programs(programs, list(data.get("PG") or []))
            for want_chrom, windows in targets:
                bam_chrom = (want_chrom if want_chrom in bam.references else None) if source_windows is not None \
                    else resolve_reference_name(want_chrom, bam.references, links=contig_links)
                if bam_chrom is None:
                    continue
                # Spanning reads only over the view (display coordinates): a plain region's one window. A lifted
                # dataset's source windows and a circular contig's two have no single window to span: not applied
                # there (the lifted export's exact-record identity is open, FIX63 report).
                region = (dict(chrom=want_chrom, start=windows[0][0], end=windows[0][1])
                          if source_windows is None and len(windows) == 1 else None)
                for k, (lo, hi) in enumerate(windows):
                    # Hide terminal gaps / Max gap, decided by the read loader over the window (a plain dataset; a
                    # lifted one's rule is per lifted record, not its source window's: not applied there).
                    gap_rejected = (terminal_gap_rejected(path, bam_chrom, lo, hi, policy.max_terminal_gap,
                                                          min_fp_quality=policy.min_fp_quality)
                                    if source_windows is None else None)
                    for read in bam.fetch(bam_chrom, lo, hi):
                        if read.is_unmapped or read.query_name not in wanted:
                            continue
                        if read.is_secondary or (lift_hidden is not None and lift_hidden(read)):
                            continue
                        why = record_exclusion(read, signal_provenance, region, policy, legacy_frame=legacy_frame,
                                               gap_rejected=gap_rejected)
                        if why is None and lifted_gap_kept is not None and (path, read.query_name, int(read.reference_start),
                                                                            bool(read.is_supplementary)) not in lifted_gap_kept:
                            why = 'terminal_gap'
                        if why is not None:
                            filtered[why] = filtered.get(why, 0) + 1
                            hidden_names.add(read.query_name)
                            continue
                        # A record across the seam overlaps an earlier window too: written from that one.
                        if any(read.reference_start < p_hi and (read.reference_end or read.reference_start + 1) > p_lo
                               for p_lo, p_hi in windows[:k]):
                            continue
                        if renames and read.has_tag("RG") and read.get_tag("RG") in renames:
                            read.set_tag("RG", renames[read.get_tag("RG")], value_type="Z")
                        if pg_renames and read.has_tag("PG") and read.get_tag("PG") in pg_renames:
                            read.set_tag("PG", pg_renames[read.get_tag("PG")], value_type="Z")
                        records.append(read)
                        found.add(read.query_name)
    if header is None:
        raise SubsetError(f"{dataset.label} has no files")
    if read_groups:
        header["RG"] = read_groups
    if programs:
        header["PG"] = programs
    out_header = _header_with_pg(header, previous=chain_end)
    records.sort(key=lambda r: (r.reference_id, r.reference_start))
    with pysam.AlignmentFile(out_path, "wb", header=out_header) as out:
        for read in records:
            out.write(read)
    hidden = hidden_names - found
    return {"records": len(records), "reads": len(found), "missing": sorted(wanted - found - hidden),
            "filtered": filtered, "hidden": len(hidden)}


def _lifted_names_kept_by_gap(dataset, chrom: str, start: int, end: int, policy) -> set:
    """(source BAM path, QNAME, source start, supplementary) of the records with a lifted row over target ``[start,
    end)`` that the terminal-gap rule (``policy``'s Max gap) keeps: the lifted rows' own membership (lift/compose),
    every other read filter off. Per record (Codex r11 H4, r12 H1: a rejected record sharing a kept record's name, in
    another library or the same molecule's other segment, is not written)."""
    from services.lift.cohort import raw_qnames
    from services.lift.reads import lifted_reads_for_region
    rows = lifted_reads_for_region(dataset, chrom, int(start), int(end), dict(
        include_layers=False, include_methylation=False, hide_terminal_gaps=False, terminal_gap_threshold=0,
        terminal_gap_rule=int(policy.max_terminal_gap), include_duplicates=True, include_qcfail=True,
        hide_uncalled=False, min_footprints=0, min_fp_quality=int(policy.min_fp_quality)))
    paths = list(dataset.paths)
    out = set()
    for r in rows:
        ll = r.get("live_lift") or {}
        lib, src = int(ll.get("library") or 0), ll.get("source") or {}
        if r.get("id") and 0 <= lib < len(paths) and src.get("start") is not None:
            out.update((paths[lib], q, int(src["start"]), bool(src.get("supplementary")))
                       for q in raw_qnames([str(r["id"])], dataset))
    return out


def filtered_empty_response(result: dict):
    """The export of reads the filters all hide: a neutral empty result (owner decision 2), not an error."""
    from fastapi.responses import JSONResponse
    from services.signal_bam_input import empty_cohort_message
    return JSONResponse({"success": True, "empty": True, "hidden": result.get("hidden", 0),
                         "message": empty_cohort_message(result.get("filtered") or {})})


def lifted_source_windows(dataset, chrom: str, start: int, end: int) -> list:
    """A lifted dataset's source windows for target ``[start, end)`` (graph primary G8): the lift plan's windows of
    every source contig the view's records come from, as ``[(contig, start, end)]`` on the dataset's BAMs."""
    from services.lift.live_lift import lift_key, plan_fetch, select_pieces
    config = dataset.live_lift
    key = lift_key(config.handle, config.haplotypes, config.settings)
    selection = select_pieces(config.handle, chrom, int(start), int(end), haplotypes=config.haplotypes,
                              settings=config.settings, key=key)
    plan = plan_fetch(selection, config.settings, fetch_range=(int(start), int(end)))
    return [(c.contig, a, b) for c in plan.contigs for a, b in c.windows]
