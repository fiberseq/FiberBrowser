"""Fast BAM read-boundary extraction helpers."""
from __future__ import annotations

import os
from typing import Optional

from utils.chrom import get_chrom_variants, resolve_reference_name
from utils.validation import is_url


def get_read_boundaries_from_bam(
    bam_path: str,
    chrom: str,
    start: int,
    end: int,
    max_reads: int = 5000,
    chrom_map: Optional[dict] = None,
    contig_links: Optional[dict] = None,
    errors: Optional[list] = None,
    max_terminal_gap: Optional[int] = None,
) -> list[tuple[int, int]]:
    """
    Extract read start/end positions without parsing tags.

    This is intentionally narrow and fast for autozoom-style operations that
    only need boundary density, not full compact-read payloads. ``max_terminal_gap``: Hide terminal gaps' Max gap
    (None: the request's): a read the read panel hides for it is no boundary.
    """
    if not is_url(bam_path) and not os.path.exists(bam_path):
        if errors is not None:   # a file that cannot be read is not "no reads pass" (Codex r4 M2)
            errors.append(f"{os.path.basename(str(bam_path))}: file not found")
        return []

    import pysam

    boundaries: list[tuple[int, int]] = []

    try:
        from services.remote_sources.opening import open_alignment_file
        with open_alignment_file(bam_path, "rb") as bam:
            actual_chrom = resolve_reference_name(chrom, bam.references, chrom_map, links=contig_links)
            if actual_chrom is None:
                return []

            count = 0
            from services.graph_lift import lift_hidden_predicate
            hidden = lift_hidden_predicate(getattr(bam, "header", None))
            from services.bam_tags import record_passes_call_rule, record_passes_read_policy
            from services.signal_evidence import record_keeps_signal, signal_header
            provenance = signal_header(getattr(bam, "header", None) or {})
            from services.signal_evidence import given_max_terminal_gap, request_min_fp_quality
            gap = given_max_terminal_gap() if max_terminal_gap is None else max_terminal_gap
            gap = max(0, int(gap or 0))
            pending: list = []

            def flush():
                # Hide terminal gaps (Max gap), as the read panel: decided on the candidates in batches (the read
                # loader's own decision, signal_bam_input.terminal_gap_rejected(records=)), so a wide autozoom
                # window costs only the reads it keeps.
                from services.compact_read_loader import gap_record_key
                from services.signal_bam_input import terminal_gap_rejected
                gone = terminal_gap_rejected(bam_path, actual_chrom, 0, 0, gap, records=list(pending),
                                             min_fp_quality=request_min_fp_quality())
                for r in pending:
                    if len(boundaries) < max_reads and gap_record_key(r) not in gone:
                        boundaries.append((r.reference_start, r.reference_end))
                pending.clear()

            for read in bam.fetch(actual_chrom, int(start), int(end)):
                if read.is_unmapped or read.is_secondary or read.is_supplementary:
                    continue
                if hidden is not None and hidden(read):
                    continue
                # The duplicate / QC-fail toggles, then Min footprints' uncalled-read rule (request).
                if not record_passes_read_policy(read):
                    continue
                if not record_passes_call_rule(read):
                    continue
                if not record_keeps_signal(read, provenance):
                    continue   # the signal filters (audit 63 B-M8)
                if gap > 0:
                    pending.append(read)
                    if len(pending) >= max(256, max_reads - len(boundaries)):
                        flush()
                        if len(boundaries) >= max_reads:
                            break
                    continue
                boundaries.append((read.reference_start, read.reference_end))
                count += 1
                if count >= max_reads:
                    break
            if pending:
                flush()
    except Exception as exc:
        print(f"Error getting read boundaries: {exc}")
        if errors is not None:
            errors.append(f"{os.path.basename(str(bam_path))}: {exc}")
        return []

    return boundaries
