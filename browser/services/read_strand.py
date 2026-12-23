"""Which strand a DAF-seq read comes from (CT or GA), from its deamination marks.

Each DAF read is one strand of one molecule: deamination shows as C->T on
one strand and G->A on the other (deam events carry type 1 = C->T / Y and
0 = G->A / R). A read with an ``st:Z`` tag takes its strand from the tag, as FiberHMM does
(the loader stores it as the read's ``strand``); otherwise the strand is the
majority type among its events in the loaded region, as FiberHMM's class run
assigns reads to its ::CT / ::GA channels. Reads with neither have no call.
"""
from __future__ import annotations

from typing import Iterable, Optional

STRANDS = ("CT", "GA")
# A read's ``strand`` when its st:Z tag is present but neither CT nor GA:
# FiberHMM gives such a read no strand ('.'), whatever its R/Y marks say.
ST_UNKNOWN = "."


def normalize_strand(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip().upper()
    if not value or value in ("BOTH", "ALL"):
        return None
    if value not in STRANDS:
        raise ValueError(f"strand must be CT or GA (got {value!r})")
    return value


def read_strand(read: dict) -> Optional[str]:
    """'CT', 'GA', or None (no deamination marks, or a tie)."""
    cached = read.get("strand")
    if cached in STRANDS:
        return cached
    if cached == ST_UNKNOWN:
        return None  # an st tag FiberHMM reads as no strand: the marks do not decide
    ct = ga = 0
    for event in read.get("deam") or ():
        kind = event[1] if isinstance(event, (list, tuple)) and len(event) > 1 else None
        if kind == 1:
            ct += 1
        elif kind == 0:
            ga += 1
    if ct == ga:
        return None
    strand = "CT" if ct > ga else "GA"
    # Marks decoded from a record whose strand fiberhmm-lift reversed are in the target frame.
    return _SWAP[strand] if read.get("lift_flipped") else strand


def st_tag_strand(value) -> Optional[str]:
    """FiberHMM's DAF strand from an ``st:Z`` tag: ``CT`` or ``GA``, else None.

    Mirrors ``fiberhmm.core.bam_reader.extract_daf_iupac_positions`` (and
    ``fiberhmm.inference.engine.daf_iupac_strand``): with an ``st`` tag the
    tag decides; only without one does the R/Y majority in SEQ."""
    value = str(value or "").strip().upper()
    return value if value in STRANDS else None


def seq_ry_strand(sequence: Optional[str]) -> Optional[str]:
    """The R/Y majority of a SEQ (Y = C->T marks, R = G->A): FiberHMM's rule
    when a read has no ``st`` tag. None on a tie or no marks."""
    upper = (sequence or "").upper()
    y, r = upper.count("Y"), upper.count("R")
    if y == r:
        return None
    return "CT" if y > r else "GA"


_SWAP = {"CT": "GA", "GA": "CT"}


def lift_flipped(read) -> bool:
    """A ``fiberhmm-lift`` record whose strand the lift reversed: its ``Yp:Z`` source
    locus (``<contig>:<pos>:<strand>``) names the other strand. FiberHMM then swapped
    ``st`` to describe the reverse-complemented SEQ (the target frame)."""
    try:
        if not read.has_tag("Yp"):
            return False
        source = str(read.get_tag("Yp")).rsplit(":", 1)[-1]
    except (AttributeError, KeyError, ValueError):
        return False
    return source in ("+", "-") and source != ("-" if read.is_reverse else "+")


def record_strand_fields(read) -> dict:
    """``{'strand': 'CT'|'GA'}`` from a record's ``st:Z`` (FiberHMM's rule; it
    then decides the read's strand over its deamination marks, see
    :func:`read_strand`), plus ``strand_conflict: True`` when the SEQ's R/Y
    marks say the other strand (``st`` not swapped when a lift reversed the
    read, ``fiberhmm-lift`` repairs it). An ``st`` that is neither CT nor GA
    gives ``{'strand': '.'}`` (present, no strand, as in FiberHMM); empty
    without an ``st`` tag (the marks decide)."""
    # Strand labels are in the molecule frame everywhere (owner, 26 Oct): a record whose strand
    # fiberhmm-lift reversed shows its source st (as live lift keeps it), while the R/Y check
    # below compares the tag as written with the SEQ it describes (both target frame).
    flipped = lift_flipped(read)
    try:
        if not read.has_tag("st"):
            if flipped:
                seq_strand = seq_ry_strand(getattr(read, "query_sequence", None))
                # Without R/Y bases the strand comes later from decoded marks (MD mismatches) in the target
                # frame: read_strand swaps that majority back for a record marked lift_flipped.
                return {"strand": _SWAP[seq_strand], "strand_frame": "molecule"} if seq_strand else {"lift_flipped": True}
            return {}
        strand = st_tag_strand(read.get_tag("st"))
    except (AttributeError, KeyError):
        return {}
    if strand is None:
        return {"strand": ST_UNKNOWN}
    seq_strand = seq_ry_strand(getattr(read, "query_sequence", None))
    out = {"strand": _SWAP[strand] if flipped else strand}
    if flipped:
        out["strand_frame"] = "molecule"
    if seq_strand is not None and seq_strand != strand:
        out["strand_conflict"] = True
    return out


def record_strand(read) -> Optional[str]:
    """A BAM record's DAF strand, 'CT' / 'GA' / None, without decoding it (the record paths: coverage, scans,
    exports): its ``st:Z`` (record_strand_fields, molecule frame), else the R/Y majority of its SEQ (FiberHMM's rule
    without a tag; swapped for a record fiberhmm-lift reversed), else None. A record whose strand only its decoded
    marks would decide is None here: a strand panel's record paths leave it out (3.1.4 merge Codex #5, #9)."""
    fields = record_strand_fields(read)
    value = fields.get("strand")
    if value in STRANDS:
        return value
    if value == ST_UNKNOWN:
        return None
    strand = None if fields.get("lift_flipped") else seq_ry_strand(getattr(read, "query_sequence", None))
    if strand is None:
        # No st tag and no R/Y bases: the C->T / G->A mismatches against the reference (MD), as the read loader's
        # marks then decide (bam_tags.parse_daf_mismatches); in the target frame, swapped for a lift-reversed record.
        try:
            from services.bam_tags import parse_daf_mismatches
            start = int(read.reference_start)
            end = int(read.reference_end or start + 1)
            events = parse_daf_mismatches(read, start, end) or ()
        except Exception:
            return None
        ct = sum(1 for e in events if len(e) > 1 and e[1] == 1)
        ga = sum(1 for e in events if len(e) > 1 and e[1] == 0)
        if ct == ga:
            return None
        strand = "CT" if ct > ga else "GA"
        return _SWAP[strand] if fields.get("lift_flipped") else strand
    return strand


_MAX_CACHED_CALLS = 500_000


def strand_calls(state, dataset_id: Optional[str]) -> dict:
    """Per-session, per-dataset strand calls, so a read keeps its strand
    whichever region it was first classified from (a wider cached region can
    see marks a clipped view doesn't)."""
    calls_by_dataset = getattr(state, "_read_strand_calls", None)
    if calls_by_dataset is None:
        calls_by_dataset = {}
        try:
            state._read_strand_calls = calls_by_dataset
        except Exception:
            return {}
    calls = calls_by_dataset.setdefault(dataset_id or "", {})
    if len(calls) > _MAX_CACHED_CALLS:
        calls.clear()
    return calls


def _lifted_strand(read: dict, calls: Optional[dict]) -> Optional[str]:
    """A lifted row's strand by molecule (graph features review): its cohort resolved it over every record of the
    molecule (prepare_lift_cohort); an explicit call is the molecule's and is cached; a call from marks defers to one
    cached before (another window, the graph view) and is cached; a molecule left without one (a tie, no marks) takes
    the cached call, else none. Never inferred from one record of the molecule alone."""
    mol = (read.get("live_lift") or {}).get("molecule")
    s = read.get("strand")
    explicit = s in STRANDS and not read.get("_fiberbrowser_inferred_strand")
    if explicit:
        if calls is not None and mol is not None:
            calls[mol] = s
        return s
    if s == ST_UNKNOWN and not read.get("_fiberbrowser_inferred_strand"):
        return None
    known = calls.get(mol) if calls is not None and mol is not None else None
    if known is not None:
        return known
    if s in STRANDS:
        if calls is not None and mol is not None:
            calls[mol] = s
        return s
    return None


def cached_read_strand(read: dict, calls: Optional[dict]) -> Optional[str]:
    if read.get("live_lift"):
        return _lifted_strand(read, calls)
    if calls is None or ((read.get("strand") in STRANDS or read.get("strand") == ST_UNKNOWN)
                         and not read.get("_fiberbrowser_inferred_strand")):
        # A record's own st:Z decides for that record; the per-name cache is
        # only for strands called from marks (records sharing a name can differ).
        return read_strand(read)
    read_id = (read.get("live_lift") or {}).get("molecule") or read.get("analysis_id") or read.get("id")
    known = calls.get(read_id)
    if known is not None:
        return known
    call = read_strand(read)
    if call is not None and read_id is not None:
        calls[read_id] = call
    return call


def filter_reads_by_strand(reads: Iterable[dict], strand: str, calls: Optional[dict] = None) -> list[dict]:
    return [read for read in reads if cached_read_strand(read, calls) == strand]


def strand_totals(before: list, after: list, total_overlapping: int, width: int) -> tuple[int, int]:
    """(overlapping, spanning) read totals for one strand.

    `before` is the unstranded read list and `after` its one-strand subset.
    When `before` is only part of the overlapping reads (spanning-only, or
    capped), the overlapping total is scaled by the strand's share.
    """
    from services.read_selection import is_read_spanning
    spanning = sum(1 for read in after if is_read_spanning(read, width))
    if len(before) >= total_overlapping:
        return len(after), spanning
    share = len(after) / max(1, len(before))
    return max(len(after), round(total_overlapping * share)), spanning
