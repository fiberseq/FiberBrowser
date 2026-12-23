"""BAM molecular tag parsing helpers."""
from __future__ import annotations

from functools import lru_cache

import array
import json
import re
from typing import Dict, List, Optional

import numpy as np

from services.diagnostics import env_flag_enabled, log_if_enabled


BAM_DIAGNOSTICS_ENV = "FIBERBROWSER_BAM_DIAGNOSTICS"
_mm_tag_warning_count = 0
_ry_detection_logged = False
_daf_mismatch_detection_logged = False
_IUPAC_RY_RE = re.compile("[RYry]")
_MM_SECTION_RE = re.compile(r"^([ACGTUN])([+-])([A-Za-z]+|[0-9]+)([.?]?)$")
_REVERSE_COMPLEMENT = str.maketrans(
    "ACGTRYMKBDHVNacgtrymkbdhvn",
    "TGCAYRKMVHDBNtgcayrkmvhdbn",
)


def interval_tag_pair(read, start_tag: str, length_tag: str):
    """A fiber interval tag pair (ns/nl footprints, as/al MSPs) as (starts, lengths), or (None, None) unless both
    tags are present and both are arrays (not a number or a string). Other producers reuse these names for scalars: Dorado writes ns:i (the
    read's signal sample count), so a basecalled ONT read without footprint tags must not count as tagged."""
    try:
        starts = read.get_tag(start_tag)
        lengths = read.get_tag(length_tag)
    except KeyError:
        return None, None
    if isinstance(starts, (int, float, str, bytes)) or isinstance(lengths, (int, float, str, bytes)):
        return None, None
    return starts, lengths


def has_interval_tags(read, start_tag: str, length_tag: str) -> bool:
    return interval_tag_pair(read, start_tag, length_tag)[0] is not None


_CALL_GROUPS = ("nuc", "msp", "tf")


def ma_head_strand_index(head: str) -> int:
    """Position of an MA section head's strand character: the first ``+``, ``-`` or ``.`` (FiberHMM 3.2.0's
    ``parse_ma_tag`` split), -1 when it has none."""
    p = head.find("+")
    m = head.find("-")
    d = head.find(".")
    if p >= 0:
        if m >= 0 and m < p:
            p = m
        if d >= 0 and d < p:
            p = d
        return p
    if m >= 0:
        return d if (d >= 0 and d < m) else m
    return d


# One interval token as FiberHMM's parse_ma_tag reads it (``int(start)``-``int(length)``); empty tokens are skipped.
# Python's int() also takes digit groups joined by single underscores (1_000).
_MA_INT = r"\d+(?:_\d+)*"
_MA_BODY_RE = re.compile(rf"(?:\s*\+?{_MA_INT}\s*-\s*[+-]?{_MA_INT}\s*)?(?:,(?:\s*\+?{_MA_INT}\s*-\s*[+-]?{_MA_INT}\s*)?)*")
# 1..18 digits per integer guarantees signed int64 fits with zero overflow risk in np.fromstring.
_MA_PLAIN_BODY_RE = re.compile(r"\A\d{1,17}-\d{1,17}(?:,\d{1,17}-\d{1,17})*\Z", re.ASCII)


def _ma_body_is_spec(body: str) -> bool:
    """Fast-path exact spec check for plain decimal ``start-length`` comma-separated bodies,
    falling back to ``_MA_BODY_RE.fullmatch`` for whitespace, signs, underscores, or empty tokens."""
    if not body:
        return True
    if _MA_PLAIN_BODY_RE.match(body) is not None:
        return True
    return _MA_BODY_RE.fullmatch(body) is not None


def ma_tag_is_spec(ma: str) -> bool:
    """Whether an MA/Ma value parses as FiberHMM 3.2.0's ``parse_ma_tag`` parses it: an integer read length first,
    and every non-empty section a head with a strand character, a colon and ``start-length`` integer intervals.
    FiberHMM rejects the whole tag otherwise ("MA head missing strand", a bad interval), so its scan, extract,
    peaks and uncalled rule see no calls in it; FiberBrowser's MA readers do the same (no calls, no layers)."""
    pieces = str(ma).split(";")
    try:
        int(pieces[0])
    except ValueError:
        return False
    for section in pieces[1:]:
        if not section:
            continue
        head, colon, body = section.partition(":")
        if not colon or ma_head_strand_index(head) < 0 or not _ma_body_is_spec(body):
            return False
    return True


def _ma_has_call_group(ma: str) -> bool:
    """Whether a spec MA/Ma value (``ma_tag_is_spec``) holds a non-empty nuc/msp/tf group."""
    pieces = str(ma).split(";")
    try:
        int(pieces[0])
    except ValueError:
        return False
    has_call = False
    for section in pieces[1:]:
        if not section:
            continue
        head, colon, body = section.partition(":")
        if not colon:
            return False
        strand_idx = ma_head_strand_index(head)
        if strand_idx < 0 or not _ma_body_is_spec(body):
            return False
        if not has_call and head[:strand_idx] in _CALL_GROUPS and body.strip(","):
            has_call = True
    return has_call


def read_has_footprint_calls(read) -> bool:
    """Whether a BAM record carries any footprint caller annotation.

    A record a caller skipped (too short, low MAPQ, no usable marks) has none:
    no non-empty MA/Ma nuc/msp/tf group and no non-empty legacy ns/nl or as/al
    array pair. Its displayed row is only a placeholder span, so footprint and
    accessibility statistics for it are unknown, not "0 footprints, 100%
    accessible"; Min footprints hides it at every threshold. A called read
    that is fully accessible (msp only, or an empty nuc group beside msp) is
    called. A record without tag access (a lightweight stub) counts as called.
    One rule for the read loaders, signal counts and read stats."""
    if not callable(getattr(read, "has_tag", None)):
        return True
    for tag in ("MA", "Ma"):
        try:
            if read.has_tag(tag) and _ma_has_call_group(str(read.get_tag(tag))):
                return True
        except (KeyError, ValueError, TypeError):
            continue
    for start_tag, length_tag in (("ns", "nl"), ("as", "al")):
        # The reader's array-pair rule: a scalar ns:i (Dorado's signal sample count) or a string is no call.
        try:
            starts, _lengths = interval_tag_pair(read, start_tag, length_tag)
            if starts is not None and len(starts):
                return True
        except (ValueError, TypeError):
            continue
    return False


_HEADER_FRAMES: dict = {}


def record_legacy_frame(read, legacy_frame=None):
    """The legacy-tag frame for a record's ns/nl calls: ``legacy_frame`` when the caller knows its file's
    (``services.legacy_frame.bam_legacy_frame_for``, what the read loader uses), else its file header's
    (``bam_legacy_frame``, cached per header), else None (decided per read). Audit 63 D-9: the record helpers
    decided the frame per read, so a soft-clipped legacy record in a header-declared molecular file was counted
    in the other frame than the display's."""
    if legacy_frame is not None:
        return legacy_frame
    header = getattr(read, "header", None)
    if header is None:
        return None
    hit = _HEADER_FRAMES.get(id(header))
    if hit is not None and hit[0] is header:
        return hit[1]
    try:
        frame = bam_legacy_frame(header)
    except Exception:
        return None
    if len(_HEADER_FRAMES) > 64:
        _HEADER_FRAMES.clear()
    _HEADER_FRAMES[id(header)] = (header, frame)
    return frame


def record_footprint_count(read, min_fp_quality: int = 0, legacy_frame=None) -> int:
    """A BAM record's footprint calls over the whole record, as the read loaders count them for Min footprints
    (``footprint_call_count``). ``min_fp_quality``: only calls of at least this quality count (MA nuc ``nq``, legacy
    ``nq``), as the loaders drop the others before counting; calls without a quality byte count. ``legacy_frame``:
    the file's legacy-tag frame (``record_legacy_frame``). A record without tag access counts as many as it needs
    (a stub)."""
    if not callable(getattr(read, "has_tag", None)):
        return 1 << 30
    legacy_frame = record_legacy_frame(read, legacy_frame)
    if int(min_fp_quality or 0) <= 0:
        return footprint_call_count(read, legacy_frame)
    q = int(min_fp_quality)

    def kept(starts, lengths, quals):
        # As the loader (map_tagged_footprints): a call is dropped when its own quality byte is below the minimum; a
        # call without one (a short quality array) stays (audit 63 B-H4).
        if quals is None:
            return list(starts), list(lengths)
        quals = list(quals)
        pairs = [(a, b) for i, (a, b) in enumerate(zip(starts, lengths)) if i >= len(quals) or int(quals[i]) >= q]
        return [a for a, _ in pairs], [b for _, b in pairs]
    try:
        arrays = record_ma_call_arrays(read)
        if "nuc" in arrays:
            starts, lengths = kept(arrays["nuc"][0], arrays["nuc"][1], arrays["nuc"][2])
            return _mapped_legacy_count(read, starts, lengths, None, seq_frame=True)
        starts, lengths = interval_tag_pair(read, "ns", "nl")
        if starts is not None:
            nq = list(read.get_tag("nq")) if read.has_tag("nq") else None
            starts, lengths = kept(list(starts), list(lengths), nq)
            return _mapped_legacy_count(read, starts, lengths, legacy_frame)
    except (KeyError, ValueError, TypeError, AttributeError):
        return 0
    return footprint_call_count(read, legacy_frame)


def record_footprint_qualities(read, legacy_frame=None) -> Optional[list]:
    """The per-call qualities of a record's footprint calls (MA nuc ``nq``, else legacy ``nq``), sorted; None when
    its calls carry none (then every call counts at any footprint quality, as record_footprint_count does)."""
    legacy_frame = record_legacy_frame(read, legacy_frame)

    # Only the calls the count keeps (those that place on the reference: footprint_call_count's mapped rule).
    def mapped(starts, lengths, quals, seq_frame):
        return sorted(int(q) for st, ln, q in zip(starts, lengths, quals)
                      if _mapped_legacy_count(read, [st], [ln], legacy_frame, seq_frame=seq_frame) > 0)
    try:
        arrays = record_ma_call_arrays(read)
        if "nuc" in arrays:
            st, ln, q = arrays["nuc"][0], arrays["nuc"][1], arrays["nuc"][2]
            return mapped(st, ln, q, True) if q is not None and len(q) == len(st) else None
        starts, lengths = interval_tag_pair(read, "ns", "nl")
        if starts is not None and read.has_tag("nq"):
            q = list(read.get_tag("nq"))
            return mapped(list(starts), list(lengths), q, False) if len(q) == len(starts) else None
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    return None


def _read_ma_only(read, ma_frame=None, family_contracts=None):
    """Fetch only the active MA (else Ma) string and its frame/contracts without reading AQ or AN.
    Returns ``(ma_str, tag_frame, contracts)`` or None when the read has neither MA nor Ma."""
    has_tag = getattr(read, "has_tag", None)
    if not callable(has_tag):
        return None
    has_ma = has_tag("MA")
    has_ma_lo = has_tag("Ma")
    if not has_ma and not has_ma_lo:
        return None
    if ma_frame is None:
        ma_frame, header_contracts = _record_ma_context(read)
        family_contracts = header_contracts if family_contracts is None else family_contracts
    if has_ma:
        ma_val = read.get_tag("MA")
        if has_ma_lo and not ma_tag_is_spec(str(ma_val)):
            return read.get_tag("Ma"), MA_ALL_MOLECULAR, family_contracts
        return ma_val, ma_frame, family_contracts
    return read.get_tag("Ma"), MA_ALL_MOLECULAR, family_contracts


def _fast_ma_nuc_eval(read, ma_str, tag_frame, family_contracts, *, threshold: int = 0):
    """Fast single-pass MA nuc evaluator for ``min_fp_quality == 0``.

    Returns ``(called, count)`` when decided cleanly from a spec MA tag carrying a non-empty
    ``nuc`` section on a fast-path CIGAR shape, or None to fall back to the general path.
    When ``threshold > 0``, stops counting early once ``count >= threshold`` and returns
    ``(True, 0)`` immediately when total ``nuc`` intervals < ``threshold`` (exact because
    mapped count <= total nuc intervals).
    """
    if not isinstance(ma_str, str):
        return None
    from services.gap_screen import _cigar_fast_mapped_shape, _sections
    try:
        sections = _sections(ma_str)
    except Exception:
        return None
    if sections is None:
        return None
    read_length = getattr(read, "query_length", 0) or 0
    is_reverse = bool(getattr(read, "is_reverse", False))
    group_frame = ma_group_frame(tag_frame)
    contracts = family_contracts or {}
    spec_by_name: Dict[str, str] = {}
    nuc_sections = []
    total_nuc = 0
    has_nuc = False
    for name, strand, qualspec, body, _base, calls in sections:
        if not name or spec_by_name.setdefault(name, qualspec) != qualspec:
            continue
        if name == "nuc":
            has_nuc = True
            if calls > 0:
                molecular = (
                    group_frame.is_molecular(name, strand)
                    or contracts.get(name, {}).get("coordinates") == CONSENSUS_MOLECULAR_COORDINATES
                )
                nuc_sections.append((body, calls, bool(molecular and is_reverse and read_length)))
                total_nuc += calls
    if not has_nuc or total_nuc == 0:
        return None
    if threshold > 0 and total_nuc < threshold:
        return True, 0
    shape = _cigar_fast_mapped_shape(read)
    if shape is None:
        return None
    aligned_blocks, first, last = shape
    leading_clip = first > 0
    count = 0
    if threshold > 0:
        for body, calls, flip in nuc_sections:
            for token in body.split(","):
                dash = token.find("-")
                q_start = int(token[:dash]) - 1
                length = int(token[dash + 1:])
                if flip:
                    q_start = read_length - (q_start + length)
                end = q_start + length - 1
                if first <= q_start < last:
                    count += 1
                    if count >= threshold:
                        return True, count
                elif aligned_blocks == 1:
                    if end >= q_start and q_start < last and end >= first:
                        count += 1
                        if count >= threshold:
                            return True, count
                elif q_start < first:
                    if (end >= q_start and end >= first) if leading_clip else True:
                        count += 1
                        if count >= threshold:
                            return True, count
        return True, count

    import numpy as np
    for body, calls, flip in nuc_sections:
        if calls >= 6:
            arr = np.fromstring(body.replace("-", ","), dtype=np.int64, sep=",").reshape(-1, 2)
            starts = arr[:, 0] - 1
            lengths = arr[:, 1]
            if flip:
                starts = read_length - (starts + lengths)
            in_span = (starts >= first) & (starts < last)
            n_in = int(in_span.sum())
            count += n_in
            if n_in < len(starts):
                rem_s = starts[~in_span]
                rem_l = lengths[~in_span]
                rem_e = rem_s + rem_l - 1
                if aligned_blocks == 1:
                    count += int(((rem_e >= rem_s) & (rem_s < last) & (rem_e >= first)).sum())
                else:
                    before = rem_s < first
                    if leading_clip:
                        count += int((before & (rem_e >= rem_s) & (rem_e >= first)).sum())
                    else:
                        count += int(before.sum())
        else:
            for token in body.split(","):
                dash = token.find("-")
                q_start = int(token[:dash]) - 1
                length = int(token[dash + 1:])
                if flip:
                    q_start = read_length - (q_start + length)
                end = q_start + length - 1
                if first <= q_start < last:
                    count += 1
                elif aligned_blocks == 1:
                    count += end >= q_start and q_start < last and end >= first
                elif q_start < first:
                    count += (end >= q_start and end >= first) if leading_clip else 1
    return True, int(count)


def record_passes_call_rule(read, hide_uncalled=None, min_footprints=None, min_fp_quality=None,
                            legacy_frame=None, *, ma_frame=None, family_contracts=None) -> bool:
    """Min footprints on one BAM record, for paths that read records themselves (not through the compact loader or
    a working set): kept unless the uncalled-read rule is on and the record has no footprint calls
    (``read_has_footprint_calls``), or it has fewer footprint calls than the threshold (``record_footprint_count``).
    ``hide_uncalled`` / ``min_footprints`` None: as the request asked (default hide, 5;
    services/signal_evidence.request_hide_uncalled / request_min_footprints); ``hide_uncalled=False`` without a
    threshold is "All reads, including uncalled". As the loaders: a QC-fail record is
    exempt (shown only by choice; FiberHMM chimeras carry no calls by design), and a supplementary record is kept
    (record-scoped: its calls sit on the primary)."""
    from services.signal_evidence import request_hide_uncalled, resolve_min_footprints
    if hide_uncalled is None:
        hide_uncalled = request_hide_uncalled()
        threshold = resolve_min_footprints(min_footprints)
    else:
        # A caller that shows uncalled reads asks for every read ("All reads, including uncalled") unless it names a
        # threshold too.
        threshold = resolve_min_footprints(min_footprints) if (hide_uncalled or min_footprints is not None) else 0
    if min_fp_quality is None:
        from services.signal_evidence import request_min_fp_quality
        min_fp_quality = request_min_fp_quality()
    q_floor = int(min_fp_quality or 0)
    if (q_floor > 0 and not getattr(read, "is_qcfail", False)
            and _quality_empties_legacy_record(read, q_floor, legacy_frame)):
        # Footprint quality before any threshold shortcut (audit 63 B-H4): the loader drops a legacy record whose
        # every footprint call falls below it, at any Min footprints ("All reads" included).
        return False
    if not hide_uncalled and threshold <= 0:
        return True
    if getattr(read, "is_qcfail", False) or getattr(read, "is_supplementary", False):
        return True
    if q_floor == 0 and callable(getattr(read, "has_tag", None)):
        ma_only = _read_ma_only(read, ma_frame, family_contracts)
        if ma_only is not None:
            fast = _fast_ma_nuc_eval(read, ma_only[0], ma_only[1], ma_only[2], threshold=threshold)
            if fast is not None:
                return fast[1] >= threshold if threshold > 0 else fast[0]
        else:
            # No MA/Ma tag: check legacy ns/nl or as/al directly without invoking MA screens.
            starts, lengths = interval_tag_pair(read, "ns", "nl")
            if starts is not None:
                if len(starts):
                    if threshold <= 0:
                        return True
                    if len(starts) < threshold:
                        return False
                    return _mapped_legacy_count(read, starts, lengths, record_legacy_frame(read, legacy_frame)) >= threshold
                # Empty ns/nl pair: footprint_call_count is 0 (never falls through to as/al complement),
                # while read_has_footprint_calls still checks non-empty as/al for threshold <= 0.
                if threshold > 0:
                    return False
                msp_starts, _msp_lengths = interval_tag_pair(read, "as", "al")
                if msp_starts is not None and len(msp_starts):
                    return True
                return not hide_uncalled
            msp_starts, msp_lengths = interval_tag_pair(read, "as", "al")
            if msp_starts is not None and len(msp_starts):
                if threshold <= 0:
                    return True
                from services.compact_read_loader import msp_complement
                comp_starts, comp_lengths = msp_complement(msp_starts, msp_lengths, getattr(read, "query_length", 0) or 0)
                return _mapped_legacy_count(read, comp_starts, comp_lengths, record_legacy_frame(read, legacy_frame)) >= threshold
            return not hide_uncalled and threshold <= 0
    from services.gap_screen import footprints_at_least
    if threshold > 0 and footprints_at_least(read, threshold, q_floor):
        return True     # proven without the full count (enough nuc calls inside the aligned span)
    if not read_has_footprint_calls(read):
        return not hide_uncalled and threshold <= 0   # as the loaders: 0 calls fall to a threshold too
    if threshold <= 0:
        return True
    return record_footprint_count(read, q_floor, legacy_frame) >= threshold


def record_is_legacy_quality_gated(read) -> bool:
    """A record whose footprints are legacy ns/nl calls only, with qualities (no MA tag): the compact loader drops it
    when no call reaches a footprint quality (``_quality_empties_legacy_record``). Compact SV entries carry it so
    the rule holds there too (merge audit 63 Codex 321 r1 #4)."""
    if not callable(getattr(read, "has_tag", None)):
        return False
    try:
        if read.has_tag("MA") or read.has_tag("Ma"):
            return False
        starts, _lengths = interval_tag_pair(read, "ns", "nl")
        return starts is not None and bool(len(starts)) and read.has_tag("nq")
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


def _quality_empties_legacy_record(read, min_fp_quality: int, legacy_frame=None) -> bool:
    """A record whose footprints are legacy ns/nl calls only (no MA tag: MA layers keep a row of their own) that
    has footprint calls, none of them at ``min_fp_quality`` or above: the compact loader leaves no row for it."""
    if not callable(getattr(read, "has_tag", None)):
        return False
    try:
        if read.has_tag("MA") or read.has_tag("Ma"):
            return False
        starts, _lengths = interval_tag_pair(read, "ns", "nl")
        if starts is None or not len(starts) or not read.has_tag("nq"):
            return False
    except (KeyError, ValueError, TypeError, AttributeError):
        return False
    return record_footprint_count(read, min_fp_quality, legacy_frame) == 0


def record_passes_read_policy(read, include_duplicates=None, include_qcfail=None) -> bool:
    """The read track's read policy on one BAM record, for paths that read records themselves (not through the
    compact loader or a working set): duplicate (0x400) and QC-fail (0x200) records are hidden unless shown.
    None: as the request asked (default hidden; services/signal_evidence.request_include_duplicates /
    request_include_qcfail)."""
    if include_duplicates is None:
        from services.signal_evidence import request_include_duplicates
        include_duplicates = request_include_duplicates()
    if include_qcfail is None:
        from services.signal_evidence import request_include_qcfail
        include_qcfail = request_include_qcfail()
    if getattr(read, "is_qcfail", False) and not include_qcfail:
        return False
    if getattr(read, "is_duplicate", False) and not include_duplicates:
        return False
    return True


_ALIGNED_OPS = (0, 7, 8)  # M, =, X


def _exact_mapped_count(read, starts, lengths) -> int:
    """The loader's own steps: CigarCoordMapper.query_to_ref + map_tagged_footprints."""
    from models.domain import CigarCoordMapper
    from services.compact_read_loader import map_tagged_footprints
    mapper = CigarCoordMapper(getattr(read, "cigartuples", None) or (), read.reference_start)
    return len(map_tagged_footprints(starts, lengths, None, mapper.query_to_ref, min_fp_quality=0))


def _mapped_legacy_count(read, starts, lengths, legacy_frame, seq_frame=False) -> int:
    """How many legacy (ns/nl, or as/al-complement) footprints the read loader places on
    the reference (its frame flip, then CigarCoordMapper + map_tagged_footprints at
    min_fp_quality 0), so Min footprints' counts agree with what it hides.

    The mapper drops a footprint only when its start has no reference position (a soft
    clip, or past the query) and no base of it is aligned; an insertion maps to its
    anchor. That needs only the soft clips and the aligned span, which pysam gives in C
    (query_alignment_start/end, get_cigar_stats). A read whose aligned part begins or ends
    with an insertion, or with a single aligned block and insertions (the mapper's
    single-block path), is mapped exactly instead."""
    from services.compact_read_loader import parse_int_tag_values
    starts, lengths = parse_int_tag_values(starts), parse_int_tag_values(lengths)
    if starts is None or lengths is None or len(starts) != len(lengths):
        return 0  # the loader skips such a read entirely
    if not starts:
        return 0
    if not seq_frame:   # MA calls (ma_call_arrays) are SEQ frame already
        molecular = read_legacy_tags_are_molecular(read, legacy_frame or (False, True))
        starts = legacy_starts_in_seq_frame(starts, lengths, read, molecular)
    cigar = getattr(read, "cigartuples", None)
    if not cigar or not hasattr(read, "get_cigar_stats"):
        return _exact_mapped_count(read, starts, lengths)
    blocks = read.get_cigar_stats()[1]
    aligned_blocks = int(blocks[0] + blocks[7] + blocks[8])
    # The fast path below holds only when the aligned part begins and ends with an aligned
    # op (M/=/X) right inside the clips (S/H). Anything else (no aligned block, or an I, D,
    # N or P next to a clip) and a single aligned block with insertions go through the
    # loader's exact mapper.
    # A zero-length op (pysam accepts ``50S0M20I200M``) would pass for an aligned edge: exact mapper.
    head = next((op for op, _length in cigar if op not in (4, 5)), None)
    tail = next((op for op, _length in reversed(cigar) if op not in (4, 5)), None)
    if (aligned_blocks == 0 or head not in (0, 7, 8) or tail not in (0, 7, 8)
            or (aligned_blocks == 1 and blocks[1]) or any(length == 0 for _op, length in cigar)):
        return _exact_mapped_count(read, starts, lengths)
    first, last = read.query_alignment_start, read.query_alignment_end  # aligned span [first, last)
    leading_clip = first > 0
    count = 0
    for start, length in zip(starts, lengths):
        end = start + length - 1
        if first <= start < last:
            count += 1
        elif aligned_blocks == 1:
            # Single aligned block: kept when the footprint overlaps it.
            count += end >= start and start < last and end >= first
        elif start < first:
            # Before the aligned span: in the leading clip (kept by its aligned part), else
            # (no clip, a negative start) mapped through the first block.
            count += (end >= start and end >= first) if leading_clip else 1
        # In the trailing clip or past the query: no reference position, no aligned base.
    return count


_HEADER_MA_CONTEXT: Dict[int, tuple] = {}


def _record_ma_context(read):
    """(MA group frame, consensus contracts) of the record's file header, cached per header object; (False, None)
    when the record carries no header (a test double)."""
    header = getattr(read, "header", None)
    if header is None:
        return False, None
    hit = _HEADER_MA_CONTEXT.get(id(header))
    if hit is not None and hit[0] is header:
        return hit[1], hit[2]
    try:
        frame, contracts = bam_ma_group_frame(header), bam_consensus_contracts(header)
    except Exception:
        frame, contracts = False, None
    if len(_HEADER_MA_CONTEXT) > 16:
        _HEADER_MA_CONTEXT.clear()
    _HEADER_MA_CONTEXT[id(header)] = (header, frame, contracts)
    return frame, contracts


def record_ma_call_arrays(read, ma_frame=None, family_contracts=None) -> Dict[str, tuple]:
    """``ma_call_arrays`` of a record's MA (else fibertools Ma, always molecular), as the compact loader reads it;
    {} when it has no MA call group. ``ma_frame``/``family_contracts``: the file's (default: from the record's
    header)."""
    from services.compact_read_loader import _read_ma_tags
    if not callable(getattr(read, "has_tag", None)):
        return {}
    if ma_frame is None:
        ma_frame, header_contracts = _record_ma_context(read)
        family_contracts = header_contracts if family_contracts is None else family_contracts
    tags = _read_ma_tags(read, ma_frame)
    if tags is None:
        return {}
    return ma_call_arrays(tags[0], tags[1], tags_are_molecular=tags[3], read_length=getattr(read, "query_length", 0) or 0,
                          is_reverse=bool(getattr(read, "is_reverse", False)), family_contracts=family_contracts) or {}


def legacy_msps_match_ma(read, ma_msp, legacy_frame=None) -> bool:
    """Whether the record's legacy ``as``/``al`` are the same accessible stretches as its MA msp group (``ma_msp``,
    from ``ma_call_arrays``, SEQ frame): a fibertools <= 0.12 FIRE run on FiberHMM output keeps FiberHMM's stretches
    and rewrites only their ``aq`` scores. The legacy stretches are put in the SEQ frame by the file's legacy-tag frame
    (``legacy_frame``, as the loaders flip them; default: decided per read) and compared once. Stale legacy tags
    (other stretches) do not match."""
    try:
        starts, lengths = interval_tag_pair(read, "as", "al")
    except (KeyError, ValueError, TypeError):
        return False
    if starts is None or ma_msp is None:
        return False
    lengths = [int(v) for v in lengths]
    molecular = read_legacy_tags_are_molecular(read, legacy_frame or (False, True))
    seq_starts = legacy_starts_in_seq_frame([int(v) for v in starts], lengths, read, molecular)
    legacy = sorted(zip(seq_starts, lengths))
    return legacy == sorted(zip((int(v) for v in ma_msp[0]), (int(v) for v in ma_msp[1])))


def footprint_call_count(read, legacy_frame=None, ma_frame=None, family_contracts=None) -> int:
    """Whole-fiber footprint calls a record carries, as the read loaders count them for "Min footprints", by family
    and MA first: its MA nuc calls that place on the reference, else its ns/nl footprints that do, else the
    stretches between its MA msp (else as/al) accessible calls that do, else its MA/Ma footprint annotations (a
    TF-only record). 0 for an uncalled record. ``legacy_frame``: the file's legacy-tag frame
    (``services.legacy_frame.bam_legacy_frame_for``; default: decided per read)."""
    try:
        ma_only = _read_ma_only(read, ma_frame, family_contracts)
        if ma_only is not None:
            fast = _fast_ma_nuc_eval(read, ma_only[0], ma_only[1], ma_only[2], threshold=0)
            if fast is not None:
                return fast[1]
        from services.compact_read_loader import msp_complement
        arrays = record_ma_call_arrays(read, ma_frame, family_contracts) if ma_only is not None else {}
        read_length = getattr(read, "query_length", 0) or 0
        if "nuc" in arrays:
            return _mapped_legacy_count(read, arrays["nuc"][0], arrays["nuc"][1], legacy_frame, seq_frame=True)
        starts, lengths = interval_tag_pair(read, "ns", "nl")
        if starts is not None:
            return _mapped_legacy_count(read, starts, lengths, legacy_frame)
        if "msp" in arrays:
            comp_starts, comp_lengths = msp_complement(arrays["msp"][0], arrays["msp"][1], read_length)
            return _mapped_legacy_count(read, comp_starts, comp_lengths, legacy_frame, seq_frame=True)
        msp_starts, msp_lengths = interval_tag_pair(read, "as", "al")
        if msp_starts is not None:
            comp_starts, comp_lengths = msp_complement(msp_starts, msp_lengths, read_length)
            return _mapped_legacy_count(read, comp_starts, comp_lengths, legacy_frame)
        from services.compact_read_loader import ma_footprint_count
        if ma_only is not None:
            return ma_footprint_count(ma_only[0])
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return 0


def footprint_call_summary(read, legacy_frame=None, *, ma_frame=None, family_contracts=None) -> tuple[bool, int]:
    """``(called, footprint calls)``: ``read_has_footprint_calls`` and, for a called
    record, ``footprint_call_count`` (0 for an uncalled one)."""
    if not callable(getattr(read, "has_tag", None)):
        return True, 0
    ma_only = _read_ma_only(read, ma_frame, family_contracts)
    if ma_only is not None:
        fast = _fast_ma_nuc_eval(read, ma_only[0], ma_only[1], ma_only[2], threshold=0)
        if fast is not None:
            return fast
        called = read_has_footprint_calls(read)
        return called, (footprint_call_count(read, legacy_frame, ma_frame, family_contracts) if called else 0)
    # No MA/Ma tag: check legacy ns/nl and as/al directly in one pass.
    try:
        starts, lengths = interval_tag_pair(read, "ns", "nl")
        if starts is not None:
            if len(starts):
                return True, _mapped_legacy_count(read, starts, lengths, legacy_frame)
            msp_starts, _msp_lengths = interval_tag_pair(read, "as", "al")
            return bool(msp_starts is not None and len(msp_starts)), 0
        msp_starts, msp_lengths = interval_tag_pair(read, "as", "al")
        if msp_starts is not None and len(msp_starts):
            from services.compact_read_loader import msp_complement
            comp_starts, comp_lengths = msp_complement(msp_starts, msp_lengths, getattr(read, "query_length", 0) or 0)
            return True, _mapped_legacy_count(read, comp_starts, comp_lengths, legacy_frame)
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return False, 0


def footprint_call_check(read, min_footprints: int, legacy_frame=None, *, ma_frame=None, family_contracts=None) -> tuple[bool, bool]:
    """Fast ``(called, few_footprints)`` for ``signal_counts``: stops counting once ``min_footprints``
    mapped calls are confirmed (and skips counting entirely when ``min_footprints <= 0``)."""
    if not callable(getattr(read, "has_tag", None)):
        return True, False
    if min_footprints <= 0:
        return read_has_footprint_calls(read), False
    ma_only = _read_ma_only(read, ma_frame, family_contracts)
    if ma_only is not None:
        fast = _fast_ma_nuc_eval(read, ma_only[0], ma_only[1], ma_only[2], threshold=min_footprints)
        if fast is not None:
            return fast[0], (fast[1] < min_footprints)
        called = read_has_footprint_calls(read)
        if not called:
            return False, False
        return True, footprint_call_count(read, legacy_frame, ma_frame, family_contracts) < min_footprints
    try:
        starts, lengths = interval_tag_pair(read, "ns", "nl")
        if starts is not None:
            if len(starts):
                if len(starts) < min_footprints:
                    return True, True
                return True, _mapped_legacy_count(read, starts, lengths, legacy_frame) < min_footprints
            msp_starts, _msp_lengths = interval_tag_pair(read, "as", "al")
            if msp_starts is not None and len(msp_starts):
                return True, True
            return False, False
        msp_starts, msp_lengths = interval_tag_pair(read, "as", "al")
        if msp_starts is not None and len(msp_starts):
            from services.compact_read_loader import msp_complement
            comp_starts, comp_lengths = msp_complement(msp_starts, msp_lengths, getattr(read, "query_length", 0) or 0)
            return True, _mapped_legacy_count(read, comp_starts, comp_lengths, legacy_frame) < min_footprints
    except (KeyError, ValueError, TypeError, AttributeError):
        pass
    return False, False


def _header_declares_coord_molecular(hdr: dict) -> bool:
    """Return True when @PG/@CO explicitly declares molecular coordinates."""
    for pg in hdr.get("PG", []) or []:
        try:
            text = " ".join(str(v) for v in pg.values())
        except AttributeError:
            text = str(pg)
        if "coord=molecular" in text.lower():
            return True
    for comment in hdr.get("CO", []) or []:
        if "coord=molecular" in str(comment).lower():
            return True
    return False


def _mm_base_position_array(sequence: str, bases: str):
    import numpy as np

    data = np.frombuffer(sequence.encode("ascii", "replace").upper(), dtype=np.uint8)
    mask = data == ord(bases[0].upper())
    for base in bases[1:]:
        mask |= data == ord(base.upper())
    return np.flatnonzero(mask)


def mm_base_positions(sequence: str, bases: str) -> list[int]:
    """Indexes of ``sequence`` whose base (case-insensitive) is one of
    ``bases``: an MM tag's candidate positions. Vectorised: a per-base Python
    loop cost ~5 ms per 20 kb read, a large share of loading deep long-read
    data with marks."""
    return _mm_base_position_array(sequence, bases).tolist()


def _coerce_header_dict(header) -> Optional[dict]:
    try:
        return header.to_dict() if hasattr(header, "to_dict") else dict(header or {})
    except Exception:
        return None


def bam_tag_diagnostics_enabled() -> bool:
    return env_flag_enabled(BAM_DIAGNOSTICS_ENV)


def log_bam_tag_diagnostic(message: str) -> None:
    log_if_enabled(BAM_DIAGNOSTICS_ENV, message)


# ---------------------------------------------------------------------------
# Frame of the legacy ns/nl/as/al (and nq/aq/lq/rq) tags.
# The rule is specified in docs/reference/footprint-tag-frame.md; FiberHMM's
# `recall-tfs --input-frame auto` implements the same rule. Keep them in step.
# ---------------------------------------------------------------------------

# fibertools-rs subcommands that (re)write ns/nl/as/al: predict-m6a (aliases
# m6a/m6A; `ft predict` in fibertools-rs 0.1-0.3), add-nucleosomes (`ft add`
# in 0.2), fire, fiber-hmm; plus their unambiguous prefixes (below).
FIBERTOOLS_FOOTPRINT_SUBCOMMANDS = frozenset(
    {"predict", "predict-m6a", "m6a", "add", "add-nucleosomes", "add-nucleosome", "fire", "fiber-hmm"})
_FIBERTOOLS_PROGRAMS = frozenset({"ft", "fibertools", "fibertools-rs"})
# fibertools accepts any unambiguous subcommand prefix (`ft add-nuc` is in real
# headers); the shortest unambiguous prefix of each footprint writer.
_FIBERTOOLS_FOOTPRINT_PREFIXES = (("add-nucleosomes", 3), ("predict-m6a", 4), ("fire", 3), ("fiber-hmm", 5))


def _is_fibertools_footprint_subcommand(token: str) -> bool:
    if token in FIBERTOOLS_FOOTPRINT_SUBCOMMANDS:
        return True
    return any(len(token) >= n and full.startswith(token) for full, n in _FIBERTOOLS_FOOTPRINT_PREFIXES)
# FiberHMM programs that write the legacy tags. Every other fiberhmm-* program
# (tag-m5c, call-m5c, dedup, merge, pair, strand-rescue-annotate, tag-consensus,
# pipeline, ...) passes them through unchanged.
FIBERHMM_FOOTPRINT_PROGRAMS = frozenset(
    {"fiberhmm-apply", "fiberhmm-call", "fiberhmm-recall-tfs", "fiberhmm-recall-nucs"})
_FIBERHMM_NAME_RE = re.compile(r"^fiberhmm(?:-[a-z0-9-]+)?$")
# @PG ID collision suffixes added by samtools/pysam when headers are merged
# (`ID.1`, `ID-61483E4`); stripped for classification only.
_PG_ID_SUFFIX_RE = re.compile(r"(?:\.\d+|-[0-9a-f]{6,8})$")
_COORD_MOLECULAR = "coord=molecular"


def _pg_id_base(ident: str) -> str:
    base = ident.lower()
    while True:
        stripped = _PG_ID_SUFFIX_RE.sub("", base)
        if stripped == base or not stripped:
            return base
        base = stripped


def _cl_tokens(cl: str) -> List[str]:
    return [token for token in str(cl or "").lower().split() if token]


def _basename(token: str) -> str:
    return token.rstrip("/").rsplit("/", 1)[-1]


def _pg_family(pg: dict) -> Optional[str]:
    """``'fibertools'``, ``'fiberhmm'`` or None (any other program).

    PN decides when present; else the ID with collision suffixes stripped; else
    the program named by the first CL token. A PN such as ``samtools`` is never
    overridden by an ID or CL that happens to mention a producer."""
    pn = str(pg.get("PN", "") or "").strip().lower()
    if pn:
        if "fibertools" in pn:
            return "fibertools"
        return "fiberhmm" if _FIBERHMM_NAME_RE.match(pn) else None
    base = _pg_id_base(str(pg.get("ID", "") or "").strip())
    if base in _FIBERTOOLS_PROGRAMS or base.startswith("fibertools"):
        return "fibertools"
    if _FIBERHMM_NAME_RE.match(base):
        return "fiberhmm"
    tokens = _cl_tokens(pg.get("CL", ""))
    program = _basename(tokens[0]) if tokens else ""
    if program in _FIBERTOOLS_PROGRAMS:
        return "fibertools"
    if _FIBERHMM_NAME_RE.match(program):
        return "fiberhmm"
    return None


def _pg_text(pg: dict) -> str:
    try:
        return " ".join(str(v) for v in pg.values()).lower()
    except AttributeError:
        return str(pg).lower()


def _pg_writer_frame(pg: dict, header_marker: bool) -> Optional[str]:
    """Frame of the legacy tags this @PG record wrote, or None if it wrote none."""
    family = _pg_family(pg)
    if family == "fibertools":
        tokens = _cl_tokens(pg.get("CL", ""))
        start = next((i + 1 for i, t in enumerate(tokens) if _basename(t) in _FIBERTOOLS_PROGRAMS), 1)
        if any(_is_fibertools_footprint_subcommand(t) for t in tokens[start:]):
            return "molecular"   # fibertools only ever writes molecular frame
        return None
    if family == "fiberhmm":
        record_marker = _COORD_MOLECULAR in _pg_text(pg)
        tokens = _cl_tokens(pg.get("CL", ""))
        names = {
            str(pg.get("PN", "") or "").strip().lower(),
            _pg_id_base(str(pg.get("ID", "") or "").strip()),
            _basename(tokens[0]) if tokens else "",
        }
        if record_marker or names & FIBERHMM_FOOTPRINT_PROGRAMS:
            return "molecular" if (record_marker or header_marker) else "seq"
    return None


def legacy_tag_frame_report(header) -> dict:
    """How the legacy ns/nl/as/al tags' frame was decided (see
    docs/reference/footprint-tag-frame.md).

    Each @PG leaf (a record no other record names as PP) starts a chain that is
    walked up through PP. The chain's frame is that of the first footprint
    writer met (the last one to run). Writers: fibertools-rs nucleosome
    commands (molecular) and FiberHMM apply/call/recall-tfs/recall-nucs
    (molecular when the record or an @CO declares coord=molecular, else SEQ).
    Header order is used as the chain only when no record has a PP field.
    Chains without a writer do not vote. Agreeing votes decide; with no votes
    an explicit coord=molecular anywhere means molecular, else SEQ (unmarked
    legacy FiberHMM). Conflicting votes (merged files) resolve to molecular
    when coord=molecular is declared anywhere, else to the majority (ties:
    SEQ), and are reported as ambiguous.
    """
    report = {"frame": "seq", "source": "default", "ambiguous": False,
              "votes": {"molecular": 0, "seq": 0}, "writers": [], "chains": 0}
    hdr = _coerce_header_dict(header)
    if hdr is None:
        return report
    pgs = [pg for pg in (hdr.get("PG", []) or []) if isinstance(pg, dict)]
    comments = [str(c).lower() for c in (hdr.get("CO", []) or [])]
    header_marker = any(_COORD_MOLECULAR in c for c in comments)
    declared = header_marker or any(_COORD_MOLECULAR in _pg_text(pg) for pg in pgs)

    frames = [_pg_writer_frame(pg, header_marker) for pg in pgs]
    ids = [str(pg.get("ID", "") or "") for pg in pgs]
    parent: List[Optional[int]] = [None] * len(pgs)
    if any("PP" in pg for pg in pgs):
        by_id: Dict[str, List[int]] = {}
        for i, ident in enumerate(ids):
            by_id.setdefault(ident, []).append(i)
        for i, pg in enumerate(pgs):
            pp = str(pg.get("PP", "") or "")
            candidates = [j for j in by_id.get(pp, []) if j != i] if pp else []
            if candidates:
                earlier = [j for j in candidates if j < i]
                parent[i] = earlier[-1] if earlier else candidates[-1]
    else:
        parent = [i - 1 if i > 0 else None for i in range(len(pgs))]
    referenced = {j for j in parent if j is not None}
    leaves = [i for i in range(len(pgs)) if i not in referenced]
    if pgs and not leaves:          # every record is someone's parent: a PP cycle
        leaves = [len(pgs) - 1]
    report["chains"] = len(leaves)

    for leaf in leaves:
        node, seen = leaf, set()
        while node is not None and node not in seen:
            seen.add(node)
            if frames[node] is not None:
                report["votes"][frames[node]] += 1
                report["writers"].append({"id": ids[node], "frame": frames[node]})
                break
            node = parent[node]

    mol, seq = report["votes"]["molecular"], report["votes"]["seq"]
    if mol and seq:
        report["ambiguous"] = True
        report["source"] = "declared" if declared else "majority"
        report["frame"] = "molecular" if (declared or mol > seq) else "seq"
    elif mol or seq:
        report["source"] = "provenance"
        report["frame"] = "molecular" if mol else "seq"
    elif declared:
        report["source"] = "declared"
        report["frame"] = "molecular"
    # No @PG evidence: FIBERHMM-CHEMISTRY does not decide (merge and pair add it while passing historical reads
    # through); the reads' own "." footprint groups do (read_legacy_tags_are_molecular).
    return report


def bam_legacy_tags_are_molecular(header) -> bool:
    """Whether a BAM's *legacy* ns/nl/as/al tags are in molecular (original
    fiber) frame rather than SEQ (query) frame; see ``legacy_tag_frame_report``.

    fibertools is molecular-native (``add_nucleosomes_to_record`` gets the m6A
    calls in original-read orientation and ``bamranges.rs`` flips ns/nl back
    for reverse reads); FiberHMM >= 2.x writes molecular frame and declares
    ``coord=molecular``; unmarked FiberHMM v1.0 output is SEQ frame. MA/AQ
    frame detection is separate (``bam_ma_aq_tags_are_molecular``).
    """
    return legacy_tag_frame_report(header)["frame"] == "molecular"


def bam_legacy_frame(header) -> tuple[bool, bool]:
    """``(molecular, unknown)`` for a BAM's legacy ns/nl/as/al tags: the header's frame
    (``legacy_tag_frame_report``) and whether the header gave no evidence at all (SEQ assumed)."""
    report = legacy_tag_frame_report(header)
    return report["frame"] == "molecular", report["source"] == "default"


def read_legacy_tags_are_molecular(read, frame: tuple[bool, bool]) -> bool:
    """A read's legacy tags' frame: the header's (the @PG chain rule). Without @PG evidence, a read whose ``MA``
    has ``.`` footprint groups (FiberHMM >= 2.13.2, which writes its legacy tags in molecular frame too) is
    molecular; otherwise SEQ (and the file check says the frame was assumed). FIBERHMM-CHEMISTRY never decides:
    merge and pair add it while passing historical reads through (FiberHMM's rule)."""
    molecular, unknown = frame
    if molecular or not unknown:
        return molecular
    try:
        return read.has_tag("MA") and ma_footprint_groups_are_molecular(read.get_tag("MA"))
    except (AttributeError, KeyError):
        return False


# FiberHMM's warning (fiberhmm.io.annotation_frame.UNVERIFIABLE_FRAME_WARNING, 3.0.1), for a BAM whose header gives
# no frame evidence while its reads carry footprints whose frame depends on it.
UNVERIFIABLE_FRAME_WARNING = ("The header has no FiberHMM/fibertools provenance, so footprint coordinates on "
                              "reverse reads can't be confirmed; re-call with FiberHMM 3.0.")
FRAME_SCAN_RECORDS = 2000
_MA_GROUP_HEAD_RE = re.compile(r"^([A-Za-z0-9_]+?)([.+-])([A-Za-z]*)$")
_frame_unverifiable_cache: Dict[tuple, bool] = {}


def read_has_frame_dependent_annotations(read) -> bool:
    """Whether ``read`` carries footprint annotations whose frame depends on the header (FiberHMM's rule of the same
    name): legacy ns/nl or as/al arrays, or MA groups other than m5C (always molecular). fibertools ``Ma`` is always
    molecular."""
    try:
        for start_tag, length_tag in (("ns", "nl"), ("as", "al")):
            if read.has_tag(start_tag) and read.has_tag(length_tag):
                value = read.get_tag(start_tag)
                if hasattr(value, "__len__") and len(value):
                    return True
        if read.has_tag("MA") and ma_tag_is_spec(str(read.get_tag("MA"))):
            for group in str(read.get_tag("MA")).split(";")[1:]:
                head, _, body = group.partition(":")
                match = _MA_GROUP_HEAD_RE.match(head)
                if match and match.group(1) not in M5C_GROUPS and body.strip(","):
                    return True
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return False


class _Descriptor:
    """An OS file descriptor with ``close()`` (pysam leaves a descriptor it was given open)."""

    def __init__(self, fd: int):
        self.fd = fd

    def close(self) -> None:
        import os
        if self.fd is not None:
            try:
                os.close(self.fd)
            finally:
                self.fd = None


def open_bam_without_index(path):
    """A BAM opened on a bare OS file descriptor, so htslib has no file name to look an index up by: not beside the
    BAM (the Library refuses some indexes: online-only, outside the folder) and not ``<fd>.bai`` / ``<fd>.csi`` in the
    working directory either (a Python file object's numeric name would be probed so). Returns ``(bam, descriptor)``;
    close both."""
    import os
    import pysam
    descriptor = _Descriptor(os.open(os.fspath(path), os.O_RDONLY))
    try:
        return pysam.AlignmentFile(descriptor.fd, "rb", check_sq=False), descriptor
    except Exception:
        descriptor.close()
        raise


def _frame_unverifiable_in(bam, scan_records: int) -> bool:
    if legacy_tag_frame_report(bam.header.to_dict())["source"] != "default":
        return False
    for index, read in enumerate(bam.fetch(until_eof=True)):
        if index >= scan_records:
            return False
        if read_has_frame_dependent_annotations(read):
            return True
    return False


def bam_frame_unverifiable(path, scan_records: int = FRAME_SCAN_RECORDS) -> bool:
    """A local BAM whose header gives no frame evidence (no footprint writer on a @PG chain, no coord=molecular) and
    whose first ``scan_records`` records carry frame-dependent footprint annotations: FiberHMM 3.0.1 warns about such
    files (``warn_if_frames_unverifiable``), and so does FiberBrowser. A warning only: nothing is drawn differently.
    Remote and unreadable files are never flagged. Cached per file (path, size, modification time). The BAM is
    opened without any index (``open_bam_without_index``): only the file itself is read."""
    import os
    if not isinstance(path, (str, os.PathLike)) or "://" in os.fspath(path):
        return False
    try:
        real = os.path.realpath(os.fspath(path))
        st = os.stat(real)
    except OSError:
        return False
    key = (real, st.st_size, st.st_mtime_ns)
    cached = _frame_unverifiable_cache.get(key)
    if cached is not None:
        return cached
    found = False
    try:
        from services.htslib_quiet import quiet_htslib
        with quiet_htslib():
            opened, handle = open_bam_without_index(real)
            try:
                found = _frame_unverifiable_in(opened, scan_records)
            finally:
                opened.close()
                handle.close()
    except Exception:
        found = False
    if len(_frame_unverifiable_cache) > 256:
        _frame_unverifiable_cache.clear()
    _frame_unverifiable_cache[key] = found
    return found


def bam_consensus_contracts(header):
    """Per-layer producer semantics; do not reinterpret preserved native layers."""
    import json
    result={}
    for comment in (_coerce_header_dict(header) or {}).get('CO',[]):
        prefix='FIBERHMM-CONSENSUS-MA:v1:'
        if comment.startswith(prefix):
            try:
                value=json.loads(comment[len(prefix):])
            except ValueError:
                continue  # a malformed contract is skipped, as FiberHMM's consensus_molecular_layers does
            if not isinstance(value, dict):
                continue
            for layer in value.get('layers',[]) or []:
                result[str(layer)]=value
    return result


def legacy_starts_in_seq_frame(starts, lengths, read, legacy_molecular: bool) -> list:
    """Legacy ns/nl (and as/al) starts in SEQ frame, ready for CIGAR mapping.

    Files whose legacy tags are molecular (``bam_legacy_tags_are_molecular``)
    count a reverse read's intervals from the molecule's own start, the genomic
    right end: flip them as the compact loader does
    (``seq_start = read_length - (start + length)``). SEQ-frame files and
    forward reads are unchanged.
    """
    read_length = getattr(read, 'query_length', 0) or 0
    if not (legacy_molecular and getattr(read, 'is_reverse', False) and read_length > 0):
        return [int(s) for s in starts]
    return [read_length - (int(s) + int(l)) for s, l in zip(starts, lengths)]


# A footprint group (nuc/msp/tf) written with the "." (unknown) strand, e.g. ``;nuc.QQQ:`` or ``;msp.:``.
_MA_DOT_FOOTPRINT_RE = re.compile(r";(?:nuc|msp|tf)\.[A-Za-z]*:")


# DddA m5C groups. Their producers (FiberHMM tag-m5c, call-m5c, pair) write every qualifier ('.', '+', '-') in
# molecular frame, whatever frame the footprint tags use.
M5C_GROUPS = frozenset({"ddda_mcg", "ddda_ucg", "ddda_mcg_hemi"})
CONSENSUS_MOLECULAR_COORDINATES = "original_source_call_in_molecular_frame"


SCAN_CONTRACT_PREFIX = "FIBERHMM-SCAN-MA:v1:"


def scan_ma_contracts(header) -> dict:
    """``group -> contract`` of the fiberhmm-scan MA groups a header declares (``@CO FIBERHMM-SCAN-MA:v1:<json>``;
    the last valid line of a group wins)."""
    try:
        hd = header if isinstance(header, dict) else header.to_dict()
    except Exception:
        return {}
    out = {}
    for comment in hd.get("CO", []) or []:
        text = str(comment)
        if not text.startswith(SCAN_CONTRACT_PREFIX):
            continue
        try:
            value = json.loads(text[len(SCAN_CONTRACT_PREFIX):])
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("group"), str):
            out[value["group"]] = value
    return out


def scan_molecular_groups(header) -> frozenset:
    """The scan groups a header declares molecular (every scan group is, unless its contract says otherwise)."""
    return frozenset(g for g, v in scan_ma_contracts(header).items() if v.get("coordinates", "molecular") == "molecular")


class MAGroupFrame:
    """The frame of each ``MA`` group of a BAM: FiberHMM's ``fiberhmm.io.annotation_frame.MAGroupFrame`` (3.0.1),
    kept here so FiberBrowser reads the same with FiberHMM 3.0.0 (docs/reference/footprint-tag-frame.md).

    m5C groups and consensus family layers are molecular; every other group follows the header rule
    (``coord=molecular`` anywhere: molecular, else SEQ), except that a header without frame evidence (no footprint
    writer on a ``@PG`` chain and no declaration: stripped ``@PG``) makes a ``.`` group molecular.
    """

    __slots__ = ("header_molecular", "evidence", "molecular_layers")

    def __init__(self, header_molecular: bool, evidence: bool, molecular_layers=frozenset()):
        self.header_molecular = bool(header_molecular)
        self.evidence = bool(evidence)
        self.molecular_layers = frozenset(molecular_layers) | M5C_GROUPS

    @classmethod
    def of_header(cls, header) -> "MAGroupFrame":
        layers = {layer for layer, contract in bam_consensus_contracts(header).items()
                  if isinstance(contract, dict) and contract.get("coordinates") == CONSENSUS_MOLECULAR_COORDINATES}
        # fiberhmm-scan groups (fpcls, nfrvar, nfrmol, nucsz, ...) are molecular whatever the header rule says
        # (contract fiberhmm.scan.v1 §6.2): a group named in a FIBERHMM-SCAN-MA line is never mirrored.
        layers |= scan_molecular_groups(header)
        return cls(bam_ma_aq_tags_are_molecular(header), legacy_tag_frame_report(header)["source"] != "default", layers)

    def is_molecular(self, name: str, strand: str) -> bool:
        return name in self.molecular_layers or ma_group_is_molecular(strand, self.header_molecular, self.evidence)

    def __bool__(self) -> bool:
        return self.header_molecular

    def __repr__(self) -> str:
        return f"MAGroupFrame(header_molecular={self.header_molecular}, evidence={self.evidence})"


# fibertools-rs Ma/Aq/An: always molecular.
MA_ALL_MOLECULAR = MAGroupFrame(True, True)


def ma_group_frame(value) -> MAGroupFrame:
    """A frame for ``value``: a :class:`MAGroupFrame` as it is; a bare header flag (callers without the header) as a
    header without frame evidence, so a ``.`` group is molecular and a ``+``/``-`` group follows the flag."""
    return value if isinstance(value, MAGroupFrame) else MAGroupFrame(bool(value), False)


class FramePolicyError(RuntimeError):
    """The annotation coordinate policy could not be determined safely."""


def bam_ma_group_frame(header) -> MAGroupFrame:
    """Read the header frame; policy/import failures must not silently mirror reads.

    Missing optional FiberHMM helpers have their own declared-header fallback.
    Unexpected runtime errors propagate rather than changing molecular to SEQ.
    """
    try:
        return MAGroupFrame.of_header(header)
    except Exception as exc:
        raise FramePolicyError(str(exc)) from exc


def ma_group_is_molecular(strand: str, header_molecular: bool, header_evidence: bool = False) -> bool:
    """One MA group's frame by the header rule, except that without header evidence a ``.`` group is molecular
    (FiberHMM's ``ma_group_is_molecular``). FiberHMM >= 2.13.2 writes every group with ``.``, always molecular, and
    declares it; FiberHMM <= 2.12 wrote SEQ-frame ``+`` groups, and tag-m5c may append groups to those strings."""
    if header_molecular:
        return True
    return (not header_evidence) and strand == "."


def ma_footprint_groups_are_molecular(ma) -> bool:
    """Whether a read's ``MA`` carries ``.`` footprint groups (nuc/msp/tf): written by FiberHMM >= 2.13.2, which
    writes the read's legacy ns/nl/as/al in molecular frame too. m5C groups (``ddda_mcg.``, appended by tag-m5c
    to historical reads) do not count."""
    return isinstance(ma, str) and _MA_DOT_FOOTPRINT_RE.search(ma) is not None


def bam_ma_aq_tags_are_molecular(header) -> bool:
    """Decide whether MA/AQ tags should be interpreted as molecular frame.

    MA/AQ tags have appeared in both SEQ-frame and molecular-frame files. Unlike
    legacy fibertools ns/nl provenance, an MA tag by itself is not a frame
    signal: current daf_timecourse BAMs carry MA intervals that match their
    unflipped ns/nl tags on reverse reads. Only honor explicit coord=molecular
    provenance for MA/AQ so unmarked files stay in SEQ/query coordinates.

    FiberHMM's shared policy (``fiberhmm.io.annotation_frame``) is used when it
    can be imported. Without it (not installed, or an older release) the same
    rule is applied here, so reverse reads in molecular files still flip instead
    of the import error silently making every file SEQ frame.
    """
    hdr = _coerce_header_dict(header)
    if hdr is None:
        return False
    try:
        from fiberhmm.io.annotation_frame import ma_annotation_frame
    except ImportError:
        return _header_declares_coord_molecular(hdr)
    return ma_annotation_frame(hdr) == 'molecular'


def _empty_mm_layers() -> Dict[str, List]:
    return {"m6a": [], "m5c": [], "deam": []}


def _warn_bad_mm_tag(read, reason: str) -> None:
    global _mm_tag_warning_count

    if bam_tag_diagnostics_enabled() and _mm_tag_warning_count < 5:
        _mm_tag_warning_count += 1
        read_name = getattr(read, "query_name", "<unnamed>")
        log_bam_tag_diagnostic(
            f"  WARNING: Corrupt MM/ML tag in read {read_name} "
            f"({reason}; skipping methylation)"
        )


def _get_optional_tag(read, primary: str, legacy: str):
    """Get a SAM tag while accepting its historical mixed-case spelling."""
    for tag in (primary, legacy):
        try:
            if read.has_tag(tag):
                return read.get_tag(tag)
        except Exception:
            continue
    return None


def _original_sequence(read) -> Optional[str]:
    """Return SEQ in the original as-sequenced orientation used by MM tags."""
    sequence = getattr(read, "query_sequence", None)
    if not isinstance(sequence, str) or not sequence:
        return None
    try:
        is_reverse = bool(read.is_reverse)
    except Exception:
        is_reverse = False
    if is_reverse:
        return sequence.translate(_REVERSE_COMPLEMENT)[::-1]
    return sequence


_MM_DELTAS_RE = re.compile(r"[0-9]+(?:,[0-9]+)*")


def _decode_mm_ml_calls(read, *, columns=False):
    """Decode raw MM/ML tags (query/SEQ coordinates, as get_aligned_pairs).

    Each MM section is decoded with numpy (cumulative deltas into the
    candidate-base array); the outcome, including every ``None`` for a corrupt
    tag, is the same as ``_decode_mm_ml_calls_reference``, which still runs
    for anything outside this path's assumptions (an ML tag that is not a
    uint8 array, a delta written with leading zeros or too many digits).
    ``columns=True`` keeps each section's positions and probabilities as arrays;
    nonstandard tags return ``_MM_REFERENCE`` for the caller's fallback.
    """
    import array
    from itertools import repeat

    import numpy as np

    mm_tag = _get_optional_tag(read, "MM", "Mm")
    if not isinstance(mm_tag, str) or not mm_tag:
        return []
    ml_values = _get_optional_tag(read, "ML", "Ml")
    if ml_values is not None and not (isinstance(ml_values, array.array) and ml_values.typecode == "B"):
        return _MM_REFERENCE if columns else _decode_mm_ml_calls_reference(read)  # nonstandard ML

    original_sequence = _original_sequence(read)
    if original_sequence is None:
        _warn_bad_mm_tag(read, "missing query sequence")
        return None
    sequence_length = len(original_sequence)
    try:
        is_reverse = bool(read.is_reverse)
    except Exception:
        is_reverse = False
    try:
        query_length = read.query_length
    except Exception:
        query_length = None
    if query_length is not None:
        try:
            query_length = int(query_length)
        except (TypeError, ValueError, OverflowError):
            _warn_bad_mm_tag(read, "invalid query length")
            return None
        if query_length != sequence_length:
            _warn_bad_mm_tag(read, "query length does not match SEQ")
            return None
    mn_tag = _get_optional_tag(read, "MN", "Mn")
    if mn_tag is not None:
        try:
            if int(mn_tag) != sequence_length:
                _warn_bad_mm_tag(read, "MN does not match SEQ length")
                return None
        except (TypeError, ValueError, OverflowError):
            _warn_bad_mm_tag(read, "invalid MN tag")
            return None

    if ml_values is not None:
        ml_array = np.frombuffer(ml_values, dtype=np.uint8) if len(ml_values) else np.zeros(0, dtype=np.uint8)
        ml_length = len(ml_array)
    else:
        ml_array = None
        ml_length = 0

    max_delta_digits = len(str(sequence_length))
    long_delta = re.compile(r"[0-9]{%d}" % (max_delta_digits + 1))
    candidate_cache = {}
    calls = []
    ml_index = 0
    for raw_section in mm_tag.split(";"):
        section = raw_section.strip()
        if not section:
            continue
        header, separator, delta_text = section.partition(',')
        match = _MM_SECTION_RE.fullmatch(header)
        if match is None:
            _warn_bad_mm_tag(read, "invalid MM section header")
            return None
        fundamental_base, _strand, raw_codes, _skip_mode = match.groups()
        if raw_codes.isdigit():
            if len(raw_codes.lstrip("0")) > 10:
                _warn_bad_mm_tag(read, "numeric modification code is too large")
                return None
            modification_codes = (int(raw_codes),)
        else:
            modification_codes = tuple(raw_codes)

        n = delta_text.count(',') + 1 if separator else 0
        if n and _MM_DELTAS_RE.fullmatch(delta_text) is None:
            _warn_bad_mm_tag(read, "invalid MM delta")
            return None
        if n > sequence_length:
            _warn_bad_mm_tag(read, "too many MM positions")
            return None
        if n and long_delta.search(delta_text) is not None:
            return _MM_REFERENCE if columns else _decode_mm_ml_calls_reference(read)  # unusual delta

        if fundamental_base not in candidate_cache:
            if fundamental_base == "N":
                candidates = np.arange(sequence_length)
            elif fundamental_base == "U":
                candidates = _mm_base_position_array(original_sequence, "TU")
            else:
                candidates = _mm_base_position_array(original_sequence, fundamental_base)
            candidate_cache[fundamental_base] = candidates
        candidates = candidate_cache[fundamental_base]
        if not n:
            continue

        deltas = np.fromstring(delta_text, dtype=np.int64, sep=",")
        if int(deltas.max()) > sequence_length:
            _warn_bad_mm_tag(read, "MM delta exceeds sequence length")
            return None
        index = np.cumsum(deltas + 1) - 1  # candidate_index after each delta (increasing)
        if int(index[-1]) >= len(candidates):
            _warn_bad_mm_tag(read, "MM delta exceeds available bases")
            return None
        positions = candidates[index]
        if is_reverse:
            positions = sequence_length - positions - 1

        n_codes = len(modification_codes)
        total = n * n_codes
        if ml_array is not None:
            probs = np.full(total, -1, dtype=np.int64)
            available = ml_array[ml_index:ml_index + total]
            probs[:len(available)] = available
        else:
            probs = np.full(total, -1, dtype=np.int64)
        ml_index += total
        if columns:
            calls.append((fundamental_base, modification_codes, positions, probs.reshape(n, n_codes)))
        elif n_codes == 1:
            calls.extend(zip(repeat(fundamental_base, total), repeat(modification_codes[0], total),
                             positions.tolist(), probs.tolist()))
        else:
            calls.extend(zip(repeat(fundamental_base, total), modification_codes * n,
                             np.repeat(positions, n_codes).tolist(), probs.tolist()))

    if ml_values is not None and ml_index != ml_length:
        _warn_bad_mm_tag(read, "ML length does not match MM calls")
        return None
    return calls


def _decode_mm_ml_calls_reference(read):
    """Decode raw MM/ML tags without invoking pysam's native decoder.

    Returned call coordinates are query/SEQ coordinates, matching
    ``AlignedSegment.get_aligned_pairs`` on both forward and reverse reads.
    """
    mm_tag = _get_optional_tag(read, "MM", "Mm")
    if not isinstance(mm_tag, str) or not mm_tag:
        return []

    original_sequence = _original_sequence(read)
    if original_sequence is None:
        _warn_bad_mm_tag(read, "missing query sequence")
        return None
    sequence_length = len(original_sequence)
    try:
        is_reverse = bool(read.is_reverse)
    except Exception:
        is_reverse = False

    try:
        query_length = read.query_length
    except Exception:
        query_length = None
    if query_length is not None:
        try:
            query_length = int(query_length)
        except (TypeError, ValueError, OverflowError):
            _warn_bad_mm_tag(read, "invalid query length")
            return None
        if query_length != sequence_length:
            _warn_bad_mm_tag(read, "query length does not match SEQ")
            return None

    mn_tag = _get_optional_tag(read, "MN", "Mn")
    if mn_tag is not None:
        try:
            if int(mn_tag) != sequence_length:
                _warn_bad_mm_tag(read, "MN does not match SEQ length")
                return None
        except (TypeError, ValueError, OverflowError):
            _warn_bad_mm_tag(read, "invalid MN tag")
            return None

    ml_values = _get_optional_tag(read, "ML", "Ml")
    if ml_values is not None:
        try:
            ml_length = len(ml_values)
        except (TypeError, ValueError, OverflowError):
            _warn_bad_mm_tag(read, "invalid ML tag")
            return None
    else:
        ml_length = 0

    candidate_cache = {}
    calls = []
    ml_index = 0

    for raw_section in mm_tag.split(";"):
        section = raw_section.strip()
        if not section:
            continue

        fields = section.split(",")
        match = _MM_SECTION_RE.fullmatch(fields[0])
        if match is None:
            _warn_bad_mm_tag(read, "invalid MM section header")
            return None

        fundamental_base, _strand, raw_codes, _skip_mode = match.groups()
        if raw_codes.isdigit():
            if len(raw_codes.lstrip("0")) > 10:
                _warn_bad_mm_tag(read, "numeric modification code is too large")
                return None
            modification_codes = (int(raw_codes),)
        else:
            modification_codes = tuple(raw_codes)

        delta_fields = fields[1:]
        if any(not field.isascii() or not field.isdigit() for field in delta_fields):
            _warn_bad_mm_tag(read, "invalid MM delta")
            return None
        if len(delta_fields) > sequence_length:
            _warn_bad_mm_tag(read, "too many MM positions")
            return None
        max_delta_digits = len(str(sequence_length))
        if any(len(field.lstrip("0") or "0") > max_delta_digits for field in delta_fields):
            _warn_bad_mm_tag(read, "MM delta exceeds sequence length")
            return None

        if fundamental_base not in candidate_cache:
            if fundamental_base == "N":
                candidates = list(range(sequence_length))
            elif fundamental_base == "U":
                candidates = mm_base_positions(original_sequence, "TU")
            else:
                candidates = mm_base_positions(original_sequence, fundamental_base)
            candidate_cache[fundamental_base] = candidates
        candidates = candidate_cache[fundamental_base]

        candidate_index = -1
        for field in delta_fields:
            delta = int(field)
            if delta > sequence_length:
                _warn_bad_mm_tag(read, "MM delta exceeds sequence length")
                return None
            candidate_index += delta + 1
            if candidate_index >= len(candidates):
                _warn_bad_mm_tag(read, "MM delta exceeds available bases")
                return None

            original_query_pos = candidates[candidate_index]
            if is_reverse:
                query_pos = sequence_length - original_query_pos - 1
            else:
                query_pos = original_query_pos

            for modification_code in modification_codes:
                probability = -1
                if ml_values is not None and ml_index < ml_length:
                    try:
                        candidate_probability = int(ml_values[ml_index])
                        if 0 <= candidate_probability <= 255:
                            probability = candidate_probability
                    except (TypeError, ValueError, OverflowError):
                        pass
                calls.append(
                    (
                        fundamental_base,
                        modification_code,
                        query_pos,
                        probability,
                    )
                )
                ml_index += 1

    if ml_values is not None and ml_index != ml_length:
        _warn_bad_mm_tag(read, "ML length does not match MM calls")
        return None
    return calls


_MM_REFERENCE = object()


def parse_mm_ml_tags_by_type(read, region_start, region_end, ml_threshold=125):
    """Keep MM sections as arrays through quality filtering and reference mapping.

    The tuple-returning decoder remains available to callers and unusual tags
    retain the reference path. Padding retains pysam's aligned-pairs semantics.
    """
    import numpy as np

    cigar = getattr(read, 'cigartuples', None)
    if not cigar or any(op not in (0, 1, 2, 3, 4, 5, 7, 8) for op, _ in cigar):
        return _parse_mm_ml_tags_by_type_reference(read, region_start, region_end, ml_threshold)
    sections = _decode_mm_ml_calls(read, columns=True)
    if sections is _MM_REFERENCE:
        return _parse_mm_ml_tags_by_type_reference(read, region_start, region_end, ml_threshold)
    by_type = _empty_mm_layers()
    if not sections:
        return by_type
    # Map only called bases. Expanding all of SEQ to a Python reference-position
    # list (then an array) costs more than decoding sparse modification calls.
    starts, ends, offsets = [], [], []
    q, r = 0, read.reference_start
    for op, length in cigar:
        if op in (0, 7, 8):
            starts.append(q)
            ends.append(q + length)
            offsets.append(r - q)
            q += length
            r += length
        elif op in (1, 4):
            q += length
        elif op in (2, 3):
            r += length
    if not ends:
        return by_type
    starts, ends, offsets = (np.asarray(values, dtype=np.int64) for values in (starts, ends, offsets))
    for base, codes, positions, probs in sections:
        for i, code in enumerate(codes):
            key = 'm6a' if code == 'a' else 'm5c' if code == 'm' else 'deam' if code in ('u', 55797) else None
            if key is None:
                continue
            query = positions[probs[:, i] >= ml_threshold]
            blocks = np.searchsorted(ends, query, side='right')
            valid = blocks < len(ends)
            query, blocks = query[valid], blocks[valid]
            aligned = query >= starts[blocks]
            mapped = query[aligned] + offsets[blocks[aligned]]
            relative = (mapped[(mapped >= region_start) & (mapped < region_end)] - region_start).tolist()
            if key == 'deam':
                flavor = (0 if base.upper() == 'G' else 1) ^ bool(getattr(read, 'is_reverse', False))
                by_type[key].extend([pos, flavor] for pos in relative)
            else:
                by_type[key].extend(relative)
    by_type['m6a'].sort()
    by_type['m5c'].sort()
    by_type['deam'].sort(key=lambda event: event[0])
    return by_type


def _parse_mm_ml_tags_by_type_reference(read, region_start, region_end, ml_threshold=125):
    """
    Parse methylation positions from BAM MM/ML tags, split by modification type.

    Returns a dict with m6a, m5c, and deam layer positions in region-relative
    reference coordinates.
    """
    calls = _decode_mm_ml_calls(read)
    if not calls:
        return _empty_mm_layers()

    try:
        # SEQ index -> reference position (None for soft-clipped/inserted bases):
        # the aligned pairs, as one list built in C. A padded CIGAR (P) keeps the
        # aligned-pairs walk, whose query index pysam advances across padding.
        if any(op == 6 for op, _length in (getattr(read, "cigartuples", None) or ())):
            pairs = {q: int(r) for q, r in read.get_aligned_pairs() if q is not None and r is not None}
            ref_positions = [pairs.get(q) for q in range(max(pairs, default=-1) + 1)]
        else:
            ref_positions = read.get_reference_positions(full_length=True)
    except Exception:
        return _empty_mm_layers()
    n_positions = len(ref_positions)

    by_type = _empty_mm_layers()
    deam_letter_codes = {"u"}
    deam_chebi_codes = {55797}

    for base, mod_type, query_pos, prob in calls:
        flavor = None
        if mod_type == "a":
            key = "m6a"
        elif mod_type == "m":
            key = "m5c"
        elif mod_type in deam_letter_codes or mod_type in deam_chebi_codes:
            key = "deam"
            flavor = 0 if (isinstance(base, str) and base.upper() == "G") else 1
            if getattr(read, "is_reverse", False):
                flavor = 1 - flavor
        else:
            continue

        if prob < ml_threshold:
            continue
        ref_pos = ref_positions[query_pos] if 0 <= query_pos < n_positions else None
        if ref_pos is None:
            continue
        if region_start <= ref_pos < region_end:
            rel = int(ref_pos - region_start)
            if key == "deam":
                by_type["deam"].append([rel, flavor])
            else:
                by_type[key].append(rel)

    by_type["m6a"].sort()
    by_type["m5c"].sort()
    if by_type["deam"]:
        by_type["deam"].sort(key=lambda x: x[0])
    return by_type


def parse_mm_ml_tags(read, region_start, region_end, ml_threshold=125):
    """Back-compat wrapper returning m6A-only positions as a flat list."""
    return parse_mm_ml_tags_by_type(read, region_start, region_end, ml_threshold).get("m6a", [])


def parse_iupac_ry_positions(read, region_start, region_end):
    """Extract DAF deamination events from IUPAC R/Y codes in read sequence."""
    global _ry_detection_logged

    seq = read.query_sequence
    if not seq:
        return []
    # Substring scans (memchr) rule out most reads far faster than a regex search.
    if "R" not in seq and "Y" not in seq and "r" not in seq and "y" not in seq:
        return []

    # Walk only aligned query slices intersecting the viewport. Building a
    # Python reference-position object for every query base and scanning marks
    # outside the viewport dominates deep DAF loads. SEQ and CIGAR are already
    # in alignment orientation, including for reverse-strand BAM records.
    cigar = getattr(read, "cigartuples", None)
    ref_start = getattr(read, "reference_start", None)
    if cigar and ref_start is not None and all(op in range(9) for op, _ in cigar):
        query_pos, ref_pos = 0, int(ref_start)
        events = []
        for op, length in cigar:
            if op in (0, 7, 8):  # M, =, X consume both coordinates
                lo = query_pos + max(0, region_start - ref_pos)
                hi = min(query_pos + length, query_pos + region_end - ref_pos, len(seq))
                if lo < hi:
                    for mark in _IUPAC_RY_RE.finditer(seq, lo, hi):
                        events.append([ref_pos + mark.start() - query_pos - region_start,
                                       0 if mark.group(0).upper() == "R" else 1])
                query_pos += length
                ref_pos += length
            elif op in (1, 4):  # insertion, soft clip
                query_pos += length
            elif op in (2, 3):  # deletion, reference skip
                ref_pos += length
            # Hard clips and padding consume neither coordinate.
            if ref_pos >= region_end:
                break
        return events

    # Lightweight read adapters without CIGAR retain the original fallback.
    match = _IUPAC_RY_RE.search(seq)
    if match is None:
        return []

    if not _ry_detection_logged and bam_tag_diagnostics_enabled():
        _ry_detection_logged = True
        log_bam_tag_diagnostic(f"  Detected IUPAC R/Y encoding in read {read.query_name} (DAF-seq deamination marks)")

    try:
        ref_positions = read.get_reference_positions(full_length=True)
    except Exception:
        try:
            aligned_pairs = {}
            for q, r in read.get_aligned_pairs():
                if q is not None and r is not None:
                    aligned_pairs[q] = int(r)
        except Exception:
            return []

        events = []
        while match is not None:
            query_pos = match.start()
            ref_pos = aligned_pairs.get(query_pos)
            if ref_pos is not None and region_start <= ref_pos < region_end:
                flavor = 0 if match.group(0).upper() == "R" else 1
                events.append([int(ref_pos - region_start), flavor])
            match = _IUPAC_RY_RE.search(seq, match.end())

        events.sort(key=lambda x: x[0])
        return events

    events = []
    while match is not None:
        query_pos = match.start()
        ref_pos = ref_positions[query_pos] if query_pos < len(ref_positions) else None
        if ref_pos is not None and region_start <= ref_pos < region_end:
            flavor = 0 if match.group(0).upper() == "R" else 1
            events.append([int(ref_pos - region_start), flavor])
        match = _IUPAC_RY_RE.search(seq, match.end())

    events.sort(key=lambda x: x[0])
    return events


_MD_TOKEN = re.compile(r"\d+|\^[A-Za-z]+|[A-Za-z]")


def _daf_mismatches_from_md(read, region_start, region_end):
    """Walk MD mismatches and CIGAR runs, without expanding every aligned base.

    MD consumes matches and deletions, but not CIGAR N skips. Keep its offset
    separate from both query and reference coordinates. Return None for an
    unsupported/inconsistent record so the established pysam path handles it.
    """
    try:
        md = read.get_tag('MD')
        cigar = read.cigartuples
        reference = read.reference_start
        sequence = read.query_sequence
    except (AttributeError, KeyError, ValueError):
        return None
    if not isinstance(md, str) or not cigar or not sequence or reference < 0:
        return None
    segments = []
    deletions = []
    md_length = query = 0
    for op, length in cigar:
        if length <= 0:
            return None
        if op in (0, 7, 8):  # M, =, X
            segments.append((md_length, md_length + length, query - md_length, reference - md_length))
            md_length += length
            query += length
            reference += length
        elif op == 2:  # D: present in MD, absent from the query
            if deletions and deletions[-1][1] == md_length:
                deletions[-1] = (deletions[-1][0], md_length + length)
            else:
                deletions.append((md_length, md_length + length))
            md_length += length
            reference += length
        elif op == 3:  # N: absent from MD and the query
            reference += length
        elif op in (1, 4):  # I, S
            query += length
        elif op != 5:  # H consumes neither; unusual operators use pysam
            return None
    if query != len(sequence):
        return None
    tokens = _MD_TOKEN.findall(md)
    if sum(map(len, tokens)) != len(md):
        return None
    events = []
    md_deletions = []
    seq_upper = sequence.upper()
    n_segments = len(segments)
    position = 0
    segment_index = 0
    if n_segments:
        seg_lo, seg_hi, seg_q_off, seg_r_off = segments[0]
    else:
        seg_lo = seg_hi = seg_q_off = seg_r_off = 0
    has_deletions = bool(deletions)
    for token in tokens:
        c0 = token[0]
        if '0' <= c0 <= '9':
            position += int(token)
            continue
        if c0 == '^':
            if not has_deletions:
                return None
            deletion_end = position + len(token) - 1
            if md_deletions and md_deletions[-1][1] == position:
                md_deletions[-1] = (md_deletions[-1][0], deletion_end)
            else:
                md_deletions.append((position, deletion_end))
            position = deletion_end
            continue
        while position >= seg_hi:
            segment_index += 1
            if segment_index >= n_segments:
                return None
            seg_lo, seg_hi, seg_q_off, seg_r_off = segments[segment_index]
        if position < seg_lo:
            return None
        ref_position = seg_r_off + position
        if region_start <= ref_position < region_end:
            if c0 == 'C' or c0 == 'c':
                if seq_upper[seg_q_off + position] == 'T':
                    events.append([ref_position - region_start, 1])
            elif c0 == 'G' or c0 == 'g':
                if seq_upper[seg_q_off + position] == 'A':
                    events.append([ref_position - region_start, 0])
        position += 1
    if position != md_length or md_deletions != deletions:
        return None
    return events


def parse_daf_mismatches(read, region_start, region_end):
    """Extract DAF deamination events from C-to-T and G-to-A mismatches."""
    global _daf_mismatch_detection_logged

    events = _daf_mismatches_from_md(read, region_start, region_end)
    if events is None:
        try:
            pairs = read.get_aligned_pairs(with_seq=True)
        except Exception:
            return []

        query_seq = read.query_sequence
        if not query_seq:
            return []

        events = []
        for qp, rp, rb in pairs:
            if qp is None or rp is None or rb is None:
                continue
            if not (region_start <= rp < region_end):
                continue
            ref_base = rb.upper()
            read_base = query_seq[qp].upper() if qp < len(query_seq) else None
            if read_base is None:
                continue
            if ref_base == "C" and read_base == "T":
                events.append([int(rp - region_start), 1])
            elif ref_base == "G" and read_base == "A":
                events.append([int(rp - region_start), 0])

    if events and not _daf_mismatch_detection_logged and bam_tag_diagnostics_enabled():
        _daf_mismatch_detection_logged = True
        log_bam_tag_diagnostic(
            f"  Detected DAF C-to-T/G-to-A mismatches in read {read.query_name} "
            f"(iter17-style reference-aligned deamination encoding)"
        )

    events.sort(key=lambda x: x[0])
    return events


def parse_deamination_opportunities(read, region_start, region_end, deam_events=None):
    """Return aligned, strand-informative C/G sites for a DAF read.

    The result is region-relative ``{"ct": [...], "ga": [...]}``. Only
    aligned query bases contribute, so a source deletion is missing evidence,
    not a protected target. Observed IUPAC Y/R or mismatch-derived events are
    restored to their canonical C/G opportunity and remain in the rug.

    ``st:Z:CT`` / ``st:Z:GA`` (FiberHMM's spelling; ``ST`` is also accepted)
    restrict the result to the assayed channel. For older files without it, the IUPAC alphabet or an observed event
    flavor can resolve a single channel. Ambiguous reads emit no opportunity
    rug rather than claiming that both strands were assayable.
    """
    sequence = (getattr(read, "query_sequence", None) or "").upper()
    if not sequence:
        return {"ct": [], "ga": []}

    joint_masks = None
    if read.has_tag('cs') and read.has_tag('MA'):
        sources = str(read.get_tag('cs')).split(';')
        if len(sources) == 2 and len(set(sources)) == 2:
            # fiberhmm-merge emits forward reference-frame SEQ and query-frame
            # deam coverage. Missing coverage is not a protection observation.
            if getattr(read, 'is_reverse', False):
                return {"ct": [], "ga": []}
            joint_masks = {'ct': set(), 'ga': set()}
            try:
                if not ma_tag_is_spec(str(read.get_tag('MA'))):
                    return {"ct": [], "ga": []}
                for group in str(read.get_tag('MA')).split(';')[1:]:
                    head, sep, body = group.partition(':')
                    if head not in ('deam+', 'deam-') or not sep: continue
                    target = joint_masks['ct' if head == 'deam+' else 'ga']
                    for interval in body.split(','):
                        start, length = map(int, interval.split('-'))
                        target.update(range(max(0,start-1),min(len(sequence),start-1+length)))
            except ValueError:
                return {"ct": [], "ga": []}

    # FiberHMM writes the strand tag as ``st:Z`` (fiberhmm-daf-encode); ``ST`` is the older spelling.
    strand_tag = str(_get_optional_tag(read, "ST", "st") or "").strip().upper()

    if joint_masks is not None:
        include_ct = include_ga = True
    elif strand_tag in {"CT", "C>T", "Y"}:
        include_ct, include_ga = True, False
    elif strand_tag in {"GA", "G>A", "R"}:
        include_ct, include_ga = False, True
    else:
        has_y = "Y" in sequence
        has_r = "R" in sequence
        event_flavors = {
            int(event[1]) if len(event) > 1 else 0
            for event in (deam_events or [])
            if event
        }
        if has_y and not has_r:
            include_ct, include_ga = True, False
        elif has_r and not has_y:
            include_ct, include_ga = False, True
        elif event_flavors == {1}:
            include_ct, include_ga = True, False
        elif event_flavors == {0}:
            include_ct, include_ga = False, True
        else:
            include_ct = include_ga = False

    try:
        reference_positions = read.get_reference_positions(full_length=True)
    except Exception:
        try:
            reference_positions = [None] * len(sequence)
            for query_pos, reference_pos in read.get_aligned_pairs():
                if (
                    query_pos is not None
                    and reference_pos is not None
                    and 0 <= query_pos < len(reference_positions)
                ):
                    reference_positions[query_pos] = int(reference_pos)
        except Exception:
            return {"ct": [], "ga": []}

    ct_sites = set()
    ga_sites = set()
    for query_pos, base in enumerate(sequence):
        reference_pos = (
            reference_positions[query_pos]
            if query_pos < len(reference_positions)
            else None
        )
        if reference_pos is None or not (region_start <= reference_pos < region_end):
            continue
        relative_pos = int(reference_pos - region_start)
        if include_ct and base in {"C", "Y"} and (joint_masks is None or query_pos in joint_masks["ct"]):
            ct_sites.add(relative_pos)
        if include_ga and base in {"G", "R"} and (joint_masks is None or query_pos in joint_masks["ga"]):
            ga_sites.add(relative_pos)

    if joint_masks is not None:
        return {"ct": sorted(ct_sites), "ga": sorted(ga_sites)}

    for event in deam_events or []:
        if not event:
            continue
        relative_pos = int(event[0])
        if not (0 <= relative_pos < region_end - region_start):
            continue
        flavor = int(event[1]) if len(event) > 1 else 0
        if flavor == 1 and include_ct:
            ct_sites.add(relative_pos)
        elif flavor == 0 and include_ga:
            ga_sites.add(relative_pos)

    return {"ct": sorted(ct_sites), "ga": sorted(ga_sites)}


# Cross-strand DAF consensus reads (fiberhmm-merge / fiberhmm-pair) record the
# reference span each strand covered as MA deam+ (CT, C->T) and deam- (GA,
# G->A). Besides the merged "deam" layer, each strand is its own layer so the
# browser can show where both strands (or only one) support the molecule.
DEAM_STRAND_LAYERS = {"+": "deam_ct", "-": "deam_ga"}


def ma_intervals(intervals_str):
    """Immutable SEQ-independent MA parse, shared by footprint and layer readers.

    Annotation offsets count malformed interval tokens too; AQ offsets count
    only valid intervals. Neither mapping, frame nor viewport is cached.
    Bound the cache by section count and bypass unusually large sections.
    """
    return (_ma_intervals if len(intervals_str) > 32768 else _cached_ma_intervals)(intervals_str)


@lru_cache(maxsize=1024)
def _cached_ma_intervals(intervals_str):
    return _ma_intervals(intervals_str)


def _ma_intervals(intervals_str):
    parsed = []
    annotations = 0
    for token in intervals_str.split(','):
        token = token.strip()
        if not token or '-' not in token:
            continue
        annotation = annotations
        annotations += 1
        try:
            start, length = map(int, token.split('-', 1))
        except ValueError:
            continue
        parsed.append((start - 1, start - 1 + length, length, annotation))
    return annotations, tuple(parsed)


@lru_cache(maxsize=1024)
def _cached_ma_query_arrays(intervals_str):
    return _ma_query_arrays(ma_intervals(intervals_str)[1])


def _ma_query_arrays(parsed):
    import numpy as np
    n = len(parsed)
    starts = np.fromiter((iv[0] for iv in parsed), dtype=np.int64, count=n)
    ends = np.fromiter((iv[1] for iv in parsed), dtype=np.int64, count=n)
    starts.flags.writeable = False
    ends.flags.writeable = False
    return starts, ends


def _aq_to_numpy(aq_values):
    """Zero-copy 1-D numpy view of AQ bytes when backed by a buffer (e.g. pysam array.array('B'))."""
    if aq_values is None or isinstance(aq_values, (int, float, bool, str)):
        return None
    if isinstance(aq_values, np.ndarray):
        return aq_values if aq_values.ndim == 1 else None
    if isinstance(aq_values, (bytes, bytearray, memoryview)):
        return np.frombuffer(aq_values, dtype=np.uint8)
    if isinstance(aq_values, array.array):
        return np.asarray(memoryview(aq_values))
    try:
        arr = np.asarray(aq_values, dtype=np.int64)
        return arr if arr.ndim == 1 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_plain_intervals_np(body: str):
    """Parse a validated plain ``start-length,...`` body directly into int64 (starts, ends, lengths) arrays."""
    arr = np.fromstring(body.replace("-", ","), dtype=np.int64, sep=",").reshape(-1, 2)
    starts = arr[:, 0] - 1
    lengths = arr[:, 1]
    ends = starts + lengths
    return starts, ends, lengths


class ParsedMA:
    """Single-parse validated MA/AQ/AN tag context shared across ``ma_call_arrays``,
    ``parse_ma_aq_tags_into_layers``, ``ma_footprint_query_spans``, and ``ma_footprint_call_extent``."""

    __slots__ = (
        "ma_str", "aq_values", "an_str", "group_frame",
        "sections", "has_call_group", "_aq_np", "_aq_np_ready",
        "_section_arrays",
    )

    def __init__(self, ma_str: str, aq_values, an_str, group_frame, sections, has_call_group: bool):
        self.ma_str = ma_str
        self.aq_values = aq_values
        self.an_str = an_str
        self.group_frame = group_frame
        self.sections = sections  # list of (section_index, name, strand, qualspec, body, is_plain)
        self.has_call_group = has_call_group
        self._aq_np = None
        self._aq_np_ready = False
        self._section_arrays: Dict[int, tuple] = {}

    def aq_numpy(self):
        if not self._aq_np_ready:
            self._aq_np = _aq_to_numpy(self.aq_values)
            self._aq_np_ready = True
        return self._aq_np

    def section_count(self, body: str, is_plain: bool) -> int:
        if is_plain:
            return body.count(",") + 1
        if not body:
            return 0
        return sum(1 for t in body.split(",") if t.strip() and "-" in t)

    def section_arrays(self, section_index: int, body: str, is_plain: bool):
        """Return ``(ann_count, starts_np, ends_np, lengths_np, parsed_or_None)`` cached per section."""
        hit = self._section_arrays.get(section_index)
        if hit is not None:
            return hit
        if is_plain:
            starts, ends, lengths = _parse_plain_intervals_np(body)
            res = (len(starts), starts, ends, lengths, None)
        else:
            ann_count, parsed = ma_intervals(body)
            if parsed:
                n = len(parsed)
                safe_limit = 10**17
                if any(abs(iv[0]) >= safe_limit or abs(iv[1]) >= safe_limit or abs(iv[2]) >= safe_limit for iv in parsed):
                    res = (ann_count, None, None, None, parsed)
                    self._section_arrays[section_index] = res
                    return res
                try:
                    starts = np.fromiter((iv[0] for iv in parsed), dtype=np.int64, count=n)
                    ends = np.fromiter((iv[1] for iv in parsed), dtype=np.int64, count=n)
                    lengths = np.fromiter((iv[2] for iv in parsed), dtype=np.int64, count=n)
                except OverflowError:
                    res = (ann_count, None, None, None, parsed)
                    self._section_arrays[section_index] = res
                    return res
            else:
                empty = np.zeros(0, dtype=np.int64)
                starts = ends = lengths = empty
            res = (ann_count, starts, ends, lengths, parsed)
        self._section_arrays[section_index] = res
        return res


def parse_ma_context(ma_str, aq_values=None, an_str=None, tags_are_molecular=False) -> Optional[ParsedMA]:
    """Validate an MA/Ma tag once and index its sections for reuse across call and layer parsers."""
    if not ma_str or not isinstance(ma_str, str):
        return None
    pieces = ma_str.split(";")
    if len(pieces) < 2:
        return None
    try:
        int(pieces[0])
    except ValueError:
        return None
    sections = []
    has_call_group = False
    plain_match = _MA_PLAIN_BODY_RE.match
    full_match = _MA_BODY_RE.fullmatch
    for section_index, part in enumerate(pieces[1:]):
        if not part:
            continue
        head, colon, body = part.partition(":")
        if not colon:
            return None
        strand_idx = ma_head_strand_index(head)
        if strand_idx < 0:
            return None
        is_plain = bool(body) and (plain_match(body) is not None)
        if not is_plain and body and full_match(body) is None:
            return None
        name = head[:strand_idx]
        strand = head[strand_idx]
        qualspec = head[strand_idx + 1:]
        if not has_call_group and name in _CALL_GROUPS and (is_plain or body.strip(",")):
            has_call_group = True
        sections.append((section_index, name, strand, qualspec, body, is_plain))
    return ParsedMA(ma_str, aq_values, an_str, ma_group_frame(tags_are_molecular), sections, has_call_group)


class _MappedSpans:
    """Array-backed mapped span container for ``_ma_region_plan`` / ``_ma_fast_section``; lazily materializes
    an index dict only if the scalar fallback loop runs."""

    __slots__ = ("keep", "left", "right", "_dict")

    def __init__(self, keep, left, right):
        self.keep = keep
        self.left = left
        self.right = right
        self._dict = None

    def __getitem__(self, idx):
        d = self._dict
        if d is None:
            d = self._dict = dict(zip(self.keep.tolist(), zip(self.left.tolist(), self.right.tolist())))
        return d[idx]


class _MASection:
    """One MA section's intervals as the parser walks them: (query start, query end, length, AQ offset, annotation
    name, call index), SEQ frame, sorted by start (reverse reads in molecular coordinates are flipped and re-sorted,
    stably, as before). Tuples are built on access, so intervals outside the view cost nothing."""

    __slots__ = (
        "parsed", "intervals_str", "aq_base", "n_qual", "names", "ann_base",
        "flip", "order", "_order_np", "_arrays", "_raw_starts", "_raw_ends", "_raw_lengths", "_n",
    )

    def __init__(self, parsed, intervals_str, aq_base, n_qual, names, ann_base, flip_length,
                 raw_arrays=None):
        self.parsed, self.intervals_str = parsed, intervals_str
        self.aq_base, self.n_qual, self.names, self.ann_base = aq_base, n_qual, names, ann_base
        self.flip = int(flip_length or 0)
        self._arrays = None
        self._order_np = None
        if raw_arrays is not None:
            self._raw_starts, self._raw_ends, self._raw_lengths = raw_arrays
            self._n = len(self._raw_starts)
        else:
            self._raw_starts = self._raw_ends = self._raw_lengths = None
            self._n = len(parsed)
        if self.flip and self._n:
            _starts, ends = self.query_arrays(raw=True)
            flipped = self.flip - ends
            if self._n > 1 and bool(np.all(flipped[:-1] > flipped[1:])):
                order_np = np.arange(self._n - 1, -1, -1, dtype=np.int64)
            else:
                order_np = np.argsort(flipped, kind="stable")
            self._order_np = order_np
            self.order = order_np.tolist()
        else:
            self.order = None

    def __len__(self):
        return self._n

    def _ensure_parsed(self):
        if self.parsed is None:
            self.parsed = tuple(zip(
                self._raw_starts.tolist(),
                self._raw_ends.tolist(),
                self._raw_lengths.tolist(),
                range(self._n),
            ))
        return self.parsed

    def __getitem__(self, i):
        k = self.order[i] if self.order is not None else i
        if self.parsed is not None:
            qs, qe, length, ann = self.parsed[k]
        else:
            qs = int(self._raw_starts[k])
            qe = int(self._raw_ends[k])
            length = int(self._raw_lengths[k])
            ann = k
        if self.flip:
            qs, qe = self.flip - qe, self.flip - qs
        a = self.ann_base + ann
        return (qs, qe, length, self.aq_base + k * self.n_qual, self.names[a] if a < len(self.names) else '', k)

    def __iter__(self):
        return (self[i] for i in range(self._n))

    def query_arrays(self, raw=False):
        """(query starts, query ends) as int64 arrays in walk order (``raw``: MA order, unflipped)."""
        if raw or self._arrays is None:
            if self._raw_starts is not None:
                base = (self._raw_starts, self._raw_ends)
            else:
                base = (_ma_query_arrays(self.parsed) if len(self.intervals_str) > 32768
                        else _cached_ma_query_arrays(self.intervals_str))
            if raw:
                return base
            if self.flip:
                order = self._order_np if self._order_np is not None else np.asarray(self.order, dtype=np.int64)
                starts, ends = base
                base = (self.flip - ends[order], self.flip - starts[order])
            self._arrays = base
        return self._arrays


def _ma_aligned_arrays(mapper, intervals):
    """The standard CIGAR mapper's MA interval projection, batched: (indices of the mapped intervals, their
    reference starts, their reference ends) as numpy arrays; None for adapters and short lists (stay scalar)."""
    from models.domain import CigarCoordMapper

    is_section = isinstance(intervals, _MASection)
    if type(mapper) is not CigarCoordMapper:
        return None
    if not is_section and len(intervals) < 16:
        return None
    if is_section and len(intervals) == 0:
        empty = np.zeros(0, dtype=np.int64)
        return empty, empty, empty
    if getattr(mapper.aligned_query_interval_to_ref, '__func__', None) is not CigarCoordMapper.aligned_query_interval_to_ref:
        return None
    if not mapper._aligned_starts:
        empty = np.zeros(0, dtype=np.int64)
        return empty, empty, empty
    try:
        if is_section:
            q0, q1 = intervals.query_arrays()
        else:
            query = np.asarray([(iv[0], iv[1]) for iv in intervals], dtype=np.int64)
            q0, q1 = query[:, 0], query[:, 1]
    except (OverflowError, ValueError):
        return None
    # Inclusive query endpoints in the scalar mapper, half-open in MA.
    arrays = mapper._aligned_arrays
    if arrays is None:
        # One read's sections share its mapper: convert its aligned blocks once.
        arrays = mapper._aligned_arrays = tuple(np.asarray(values, dtype=np.int64) for values in (
            mapper._aligned_starts, mapper._aligned_ends, mapper._aligned_offsets))
    starts, ends, offsets = arrays
    first = np.searchsorted(ends, q0, side='right')
    last = np.searchsorted(starts, q1 - 1, side='right') - 1
    valid = (q1 > q0) & (first <= last)
    indices = np.flatnonzero(valid)
    first, last = first[valid], last[valid]
    left = np.maximum(q0[valid], starts[first]) + offsets[first]
    right = np.minimum(q1[valid], ends[last]) + offsets[last]
    return indices, left, right


def _ma_aligned_intervals(mapper, intervals):
    """Batch the standard CIGAR mapper's MA interval projection; adapters stay scalar."""
    arrays = _ma_aligned_arrays(mapper, intervals)
    if arrays is None:
        return None
    indices, left, right = arrays
    result = [(None, None)] * len(intervals)
    for index, lo, hi in zip(indices.tolist(), left.tolist(), right.tolist()):
        result[index] = (lo, hi)
    return result


def _ma_region_plan(mapper, intervals, region_start: int, region_end: int, keep_unmapped: bool):
    """For a batched section: (interval indices that can reach [region_start, region_end), their reference spans by
    index, whether any interval maps to a non-empty span). Intervals mapped wholly outside the region are left out
    before the per-interval loop (it would skip them); unmapped ones stay when ``keep_unmapped`` (nucleosome envelope
    groups map them to the nearest aligned base). None: not batched, walk every interval."""
    arrays = _ma_aligned_arrays(mapper, intervals)
    if arrays is None:
        return None
    indices, left, right = arrays
    present = bool(np.any(right > left))
    inside = (right > region_start) & (left < region_end)
    keep = indices[inside]
    left_in = left[inside]
    right_in = right[inside]
    if keep_unmapped and len(indices) < len(intervals):
        spans = dict(zip(keep.tolist(), zip(left_in.tolist(), right_in.tolist())))
        unmapped = np.setdiff1d(np.arange(len(intervals)), indices, assume_unique=True)
        order = np.union1d(keep, unmapped).tolist()
        for index in unmapped.tolist():
            spans[index] = (None, None)
        return order, spans, present
    return keep.tolist(), _MappedSpans(keep, left_in, right_in), present


def _aq_array(aq_values, aq_list):
    arr = _aq_to_numpy(aq_values)
    if arr is not None:
        return arr
    return np.asarray(aq_list if aq_list is not None else [], dtype=np.int64)


def _ma_fast_section(section, walk, spans, region_start: int, region_end: int, aq, n_qual: int, keep_source: bool,
                     edges, *, skip_here=None, name=None, skipped_in_region=None, skipped_spans=None):
    """The per-interval loop of parse_ma_aq_tags_into_layers for a batched section, in numpy: (intervals, source
    intervals, annotation names, quality columns or None), exactly as the loop builds them. None (use the loop)
    when an interval to walk has no aligned base (envelope groups) or a quality slice would run past the AQ bytes."""
    if isinstance(spans, _MappedSpans):
        lo = spans.left
        hi = spans.right
        walk_arr = spans.keep
    else:
        pairs = [spans[i] for i in walk]
        if any(p[0] is None for p in pairs):
            return None
        n = len(pairs)
        lo = np.fromiter((p[0] for p in pairs), dtype=np.int64, count=n)
        hi = np.fromiter((p[1] for p in pairs), dtype=np.int64, count=n)
        walk_arr = np.asarray(walk, dtype=np.int64)

    if len(lo) == 0:
        return [], [], [], ([[] for _ in range(n_qual)] if n_qual else None)

    cs = np.maximum(lo, region_start)
    ce = np.minimum(hi, region_end)
    keep = ce > cs
    if not bool(keep.any()):
        return [], [], [], ([[] for _ in range(n_qual)] if n_qual else None)

    dropped_indices = None
    if skip_here:
        q0_all, q1_all = section.query_arrays()
        q0_w = q0_all[walk_arr]
        q1_w = q1_all[walk_arr]
        dropped = np.zeros(len(walk_arr), dtype=np.bool_)
        for s_q0, s_q1 in skip_here:
            dropped |= (q0_w == s_q0) & (q1_w == s_q1)
        dropped_kept = keep & dropped
        if bool(dropped_kept.any()):
            if skipped_in_region is not None or skipped_spans is not None:
                dropped_indices = np.flatnonzero(dropped_kept).tolist()
            keep = keep & (~dropped)
            if not bool(keep.any()):
                if dropped_indices:
                    for idx in dropped_indices:
                        if skipped_in_region is not None:
                            skipped_in_region.append(name)
                        if skipped_spans is not None:
                            skipped_spans.append([int(cs[idx]), int(ce[idx])])
                return [], [], [], ([[] for _ in range(n_qual)] if n_qual else None)

    kept_walk = walk_arr[keep]
    order_np = section._order_np
    ks_arr = order_np[kept_walk] if order_np is not None else kept_walk

    if n_qual:
        starts = section.aq_base + ks_arr * n_qual
        if aq is None or int(starts.max()) + n_qual > len(aq):
            return None
        columns = [aq[starts + c] for c in range(n_qual)]
        if edges is not None:
            left, right = edges
            if 0 <= left < n_qual and 0 <= right < n_qual:
                columns[left], columns[right] = columns[right], columns[left]
        qual_out = [c.tolist() for c in columns]
    else:
        qual_out = None

    if dropped_indices:
        for idx in dropped_indices:
            if skipped_in_region is not None:
                skipped_in_region.append(name)
            if skipped_spans is not None:
                skipped_spans.append([int(cs[idx]), int(ce[idx])])

    if section._raw_lengths is not None:
        lengths = section._raw_lengths[ks_arr].tolist()
    else:
        parsed = section.parsed
        lengths = [int(parsed[k][2]) for k in ks_arr.tolist()]

    names = section.names
    if names:
        n_names = len(names)
        ann_base = section.ann_base
        if section.parsed is not None:
            parsed = section.parsed
            annotation_names = [
                str((names[ann_base + parsed[k][3]] if ann_base + parsed[k][3] < n_names else '') or "")
                for k in ks_arr.tolist()
            ]
        else:
            annotation_names = [
                str((names[ann_base + k] if ann_base + k < n_names else '') or "")
                for k in ks_arr.tolist()
            ]
    else:
        annotation_names = []

    cs_rel = (cs[keep] - region_start).tolist()
    ce_rel = (ce[keep] - region_start).tolist()
    intervals = [[a, b, l] for a, b, l in zip(cs_rel, ce_rel, lengths)]
    sources = (
        [[a, b, l] for a, b, l in zip((lo[keep] - region_start).tolist(), (hi[keep] - region_start).tolist(), lengths)]
        if keep_source else []
    )
    return intervals, sources, annotation_names, qual_out


def ma_call_arrays(ma_str, aq_values, *, tags_are_molecular=False, read_length: int = 0, is_reverse: bool = False,
                   family_contracts=None, parsed_ma: Optional[ParsedMA] = None) -> Optional[Dict[str, tuple]]:
    """A record's MA call groups as the legacy tag arrays the read rows are built from, or None when the MA holds no
    call group (``_ma_has_call_group``). Read first, by family: a record whose MA has a nuc group never reads
    ``ns``/``nl``, one whose MA has an msp group never reads ``as``/``al``.

    Returns ``{"nuc": (starts, lengths, nq, lq, rq), "msp": (starts, lengths, aq)}`` for the groups present, in the
    SEQ frame (molecular-frame reverse reads flipped, and their left/right edge bytes swapped, as
    ``parse_ma_aq_tags_into_layers`` does), sorted by start; quality lists are None when AQ has no bytes for them.
    The same section, frame and AQ-offset rules as the layer parser: a nameless section's bytes are stepped over;
    a later same-name section with another quality spec is skipped (its bytes stepped over). ``nuc`` maps to
    ``ns``/``nl`` (its first quality byte is ``nq``, then ``lq``/``rq``), ``msp`` to ``as``/``al`` (``aq``):
    FiberHMM writes both forms from the same calls."""
    if parsed_ma is None:
        parsed_ma = parse_ma_context(ma_str, aq_values, None, tags_are_molecular)
    if parsed_ma is None or not parsed_ma.has_call_group:
        return None

    group_frame = parsed_ma.group_frame
    aq_np = parsed_ma.aq_numpy()
    aq_len = len(aq_np) if aq_np is not None else 0
    cursor = 0
    spec_by_name: Dict[str, str] = {}
    # Single-section fast store: name -> (starts_np, lengths_np, q0_np, lq_np, rq_np, have_q) or merged rows list
    fast_single: Dict[str, tuple] = {}
    merged_rows: Dict[str, list] = {}
    contracts = family_contracts or {}

    for section_index, name, strand, qualspec, body, is_plain in parsed_ma.sections:
        n_qual = len(qualspec)
        if not name or spec_by_name.setdefault(name, qualspec) != qualspec:
            cursor += n_qual * parsed_ma.section_count(body, is_plain)
            continue
        if name != "nuc" and name != "msp":
            cursor += n_qual * parsed_ma.section_count(body, is_plain)
            continue

        _ann_count, raw_starts, raw_ends, raw_lengths, parsed_fallback = parsed_ma.section_arrays(section_index, body, is_plain)
        n = len(raw_starts) if raw_starts is not None else len(parsed_fallback)
        base = cursor
        cursor += n_qual * n

        molecular = (
            group_frame.is_molecular(name, strand)
            or contracts.get(name, {}).get("coordinates") == CONSENSUS_MOLECULAR_COORDINATES
        )
        flip = bool(molecular and is_reverse and read_length)

        if raw_starts is not None and name not in fast_single and name not in merged_rows:
            if n == 0:
                fast_single[name] = (raw_starts, raw_lengths, None, None, None, False)
                continue
            starts = (read_length - raw_ends) if flip else raw_starts
            lengths = raw_lengths
            order = None
            if n > 1:
                if bool(np.all(starts[:-1] <= starts[1:])):
                    order = None
                elif bool(np.all(starts[:-1] > starts[1:])):
                    order = slice(None, None, -1)
                else:
                    order = np.argsort(starts, kind="stable")
            if order is not None:
                starts = starts[order]
                lengths = lengths[order]
            have = bool(n_qual and aq_np is not None and base + n * n_qual <= aq_len)
            q0 = lq = rq = None
            if have:
                sec_aq = aq_np[base:base + n * n_qual].reshape(n, n_qual)
                if order is not None:
                    sec_aq = sec_aq[order]
                q0 = sec_aq[:, 0]
                if name == "nuc" and n_qual >= 3:
                    if flip:
                        lq, rq = sec_aq[:, 2], sec_aq[:, 1]
                    else:
                        lq, rq = sec_aq[:, 1], sec_aq[:, 2]
            fast_single[name] = (starts, lengths, q0, lq, rq, have)
        else:
            # Rare multi-section same-name group (e.g., nuc+ and nuc-): merge identically to original.
            if name in fast_single:
                s0, l0, q0, lq0, rq0, have0 = fast_single.pop(name)
                if have0 and q0 is not None:
                    if name == "nuc" and lq0 is not None and rq0 is not None:
                        prev_rows = list(zip(s0.tolist(), l0.tolist(),
                                             zip(q0.tolist(), lq0.tolist(), rq0.tolist())))
                    else:
                        prev_rows = [(a, b, (c,)) for a, b, c in zip(s0.tolist(), l0.tolist(), q0.tolist())]
                else:
                    prev_rows = [(a, b, None) for a, b in zip(s0.tolist(), l0.tolist())]
                merged_rows[name] = prev_rows
            aq_list = aq_np.tolist() if aq_np is not None else []
            rows = []
            iterable = (
                zip(raw_starts.tolist(), raw_ends.tolist(), raw_lengths.tolist())
                if raw_starts is not None
                else ((iv[0], iv[1], iv[2]) for iv in parsed_fallback)
            )
            for k, (q_start, q_end, length) in enumerate(iterable):
                if flip:
                    q_start, q_end = read_length - q_end, read_length - q_start
                off = base + k * n_qual
                quals = aq_list[off:off + n_qual] if n_qual and off + n_qual <= aq_len else None
                if flip and name == "nuc" and quals is not None and len(quals) >= 3:
                    quals = [quals[0], quals[2], quals[1], *quals[3:]]
                rows.append((q_start, length, quals))
            merged_rows[name] = sorted(merged_rows.get(name, []) + rows, key=lambda r: r[0])

    result: Dict[str, tuple] = {}
    for name, (starts, lengths, q0, lq, rq, have) in fast_single.items():
        if name == "nuc":
            result["nuc"] = (
                starts.tolist(),
                lengths.tolist(),
                q0.tolist() if have and q0 is not None else None,
                lq.tolist() if have and lq is not None else None,
                rq.tolist() if have and rq is not None else None,
            )
        else:
            result["msp"] = (
                starts.tolist(),
                lengths.tolist(),
                q0.tolist() if have and q0 is not None else None,
            )
    for name, rows in merged_rows.items():
        starts = [r[0] for r in rows]
        lengths = [r[1] for r in rows]
        have = all(r[2] is not None for r in rows) and bool(rows)
        first = [int(r[2][0]) for r in rows] if have else None
        if name == "nuc":
            lq = rq = None
            if have and all(len(r[2]) >= 3 for r in rows):
                lq, rq = [int(r[2][1]) for r in rows], [int(r[2][2]) for r in rows]
            result["nuc"] = (starts, lengths, first, lq, rq)
        else:
            result["msp"] = (starts, lengths, first)
    return result


_KNOWN_QUAL_NAMES = {
    ("nuc", 3): ["nq", "lq", "rq"],
    ("tf", 3): ["tq", "el", "er"],
    ("nuc_sr", 3): ["q0", "q1", "q2"],
    ("tf_sr", 3): ["q0", "q1", "q2"],
    ("tf_sr", 5): ["q0", "q1", "q2", "fi", "fq"],
    ("tf_consensus", 4): ["tq", "fi", "fq", "op"],
    ("tf_cross_consensus", 4): ["tq", "fi", "fq", "op"],
    ("tf_consensus", 5): ["tq", "fi", "fq", "op", "sq"],
    ("tf_cross_consensus", 5): ["tq", "fi", "fq", "op", "sq"],
    ("tf_consensus", 6): ["tq", "fi", "fq", "op", "sq", "q0"],
    ("tf_cross_consensus", 6): ["tq", "fi", "fq", "op", "sq", "q0"],
    ("msp", 1): ["aq"],
    ("fp_v2", 1): ["nq"],
    ("nucsz", 4): ["coarse", "named", "posterior", "z"],
    ("nucsz", 3): ["coarse", "posterior", "z"],
    ("nucseg", 3): ["code", "posterior_or_llr10", "q_hat_minus_100_or_count"],
    ("nucreg", 2): ["score", "period"],
    ("nucpatch", 3): ["score", "period", "flags"],
}


def parse_ma_aq_tags_into_layers(ma_str: str, aq_values, coord_mapper,
                                 region_start: int, region_end: int,
                                 include_names=None,
                                 an_str: str | None = None,
                                 include_qualities: bool = True,
                                 read_length: int = 0,
                                 is_reverse: bool = False,
                                 tags_are_molecular: "bool | MAGroupFrame" = False,
                                 family_contracts=None,
                                 skip_query_spans=None,
                                 skip_span_layers=(),
                                 skipped_in_region=None,
                                 skipped_spans=None,
                                 present_names=None,
                                 call_meta=None,
                                 keep_source: bool = False,
                                 parsed_ma: Optional[ParsedMA] = None) -> Dict[str, Dict]:
    """Parse fiberseq MA:Z + AQ:B:C tags into a layers dict.

    ``keep_source``: every layer keeps ``source_intervals`` (each call's whole reference span, unclipped by the
    region, parallel to ``intervals``), as family layers always do: analyses that must read a call whole whatever
    region they load (State rules, audit 63 e8) ask for it; the display does not.

    By default MA/AQ intervals are treated as SEQ/query-frame offsets, matching
    the legacy ns/nl frame used by unmarked FiberHMM BAMs. If the BAM declares
    molecular coordinates, reverse-mapped reads are flipped to SEQ frame before
    CIGAR mapping (``seq_start = read_length - (mol_start + length)``) and their
    left/right edge-sharpness bytes (el/er, lq/rq) are swapped because the
    molecular-left edge is the genomic-right edge.

    ``an_str`` carries optional per-interval annotation names (AN:Z), surfaced as
    ``annotation_name`` on each parsed layer interval.

    ``skip_query_spans``: SEQ-frame query ``(start, end)`` calls of the
    ``skip_span_layers`` sections that are left out (dropped read-end
    footprints); their quality bytes and names are still stepped over.
    ``skipped_in_region``: a list that receives the layer name of each skipped
    call that would have been drawn in the region; ``skipped_spans`` one that
    receives its absolute reference span (live lift's per-record rules).
    ``present_names``: a set receiving mapped layer names before viewport clipping.
    ``call_meta``: ``(read_length, lead_hard_clip, is_reverse)`` of the record, for
    live lift (services/lift): each layer then carries ``_fiberbrowser_calls``,
    parallel to its intervals, ``[call_id, mol_start, mol_end)`` with the stable
    ``call_id`` ``"MA<section>:<index>"`` and the call's molecular span.
    """
    if parsed_ma is None:
        parsed_ma = parse_ma_context(ma_str, aq_values, an_str, tags_are_molecular)
    if parsed_ma is None:
        return {}
    group_frame = parsed_ma.group_frame

    aq_list = None  # Built lazily only if the scalar fallback path executes
    aq_array = parsed_ma.aq_numpy() if (include_qualities and aq_values is parsed_ma.aq_values) else None
    aq_cursor = 0
    annotation_names = (
        [name if name != "." else "" for name in an_str.split(",")]
        if an_str and isinstance(an_str, str)
        else []
    )
    ann_cursor = 0
    layers: Dict[str, Dict] = {}
    include_set = (include_names if isinstance(include_names, (set, frozenset))
                   else set(include_names)) if include_names is not None else None
    query_interval_to_ref = getattr(coord_mapper, "aligned_query_interval_to_ref", None) or getattr(coord_mapper, "query_interval_to_ref", None)
    contracts = family_contracts or {}

    # One logical MA type may be written as several strand sections (e.g.
    # fiberhmm-merge's deam+/deam-, or ctcf+Q/ctcf-Q). They are one layer:
    # later sections are merged into the first. A section whose quality spec
    # differs from the first one's cannot share its quality tracks and is
    # skipped (its AQ bytes and AN names are still stepped over).
    spec_by_name: Dict[str, str] = {}

    for section_index, name, strand_char, qualspec, intervals_str, is_plain in parsed_ma.sections:
        if not name:
            # A nameless group (FiberHMM reads it, no layer has it): its quality bytes and names are stepped over,
            # so the next group's line up.
            interval_count = parsed_ma.section_count(intervals_str, is_plain)
            if include_qualities:
                aq_cursor += len(qualspec) * interval_count
            ann_cursor += interval_count
            continue
        strand_layer = DEAM_STRAND_LAYERS.get(strand_char) if name == "deam" else None
        want_strand_layer = strand_layer is not None and (include_set is None or strand_layer in include_set)
        n_qual_per = len(qualspec)

        keep_layer = include_set is None or name in include_set or want_strand_layer
        if keep_layer:
            first_spec = spec_by_name.setdefault(name, qualspec)
            if first_spec != qualspec:
                log_bam_tag_diagnostic(
                    f"MA type {name!r}: section quality spec {qualspec!r} differs from "
                    f"{first_spec!r}; skipping that section"
                )
                keep_layer = False
        if not keep_layer:
            interval_count = parsed_ma.section_count(intervals_str, is_plain)
            if include_qualities and n_qual_per > 0:
                aq_cursor += n_qual_per * interval_count
            ann_cursor += interval_count
            continue

        qual_names = _KNOWN_QUAL_NAMES.get((name, n_qual_per))
        qual_names = list(qual_names) if qual_names is not None else [f"q{i}" for i in range(n_qual_per)]

        annotation_count, raw_starts, raw_ends, raw_lengths, parsed = parsed_ma.section_arrays(
            section_index, intervals_str, is_plain
        )
        section_aq, section_ann = aq_cursor, ann_cursor
        ann_cursor += annotation_count
        if include_qualities:
            aq_cursor += (len(raw_starts) if raw_starts is not None else len(parsed)) * n_qual_per

        # Molecular -> SEQ frame for reverse reads. Flipping reverses interval
        # order, so re-sort by SEQ start (the qual cursor rides along with each
        # interval, and the el/er swap happens at qual-extraction below) to keep
        # the downstream genomic mapping ascending.
        contract = contracts.get(name, {})
        # Per group (MAGroupFrame): m5C groups and consensus layers molecular; others the header rule, a "." group
        # molecular only when the header has no frame evidence.
        molecular = (
            group_frame.is_molecular(name, strand_char)
            or contract.get('coordinates') == CONSENSUS_MOLECULAR_COORDINATES
        )
        flip_molecular_reverse = bool(molecular and is_reverse and read_length)
        if flip_molecular_reverse:
            edge_l_idx = qual_names.index('el') if 'el' in qual_names else (
                qual_names.index('lq') if 'lq' in qual_names else (
                    qual_names.index('q1') if name in {'nuc_sr', 'tf_sr'} and 'q1' in qual_names else -1
                )
            )
            edge_r_idx = qual_names.index('er') if 'er' in qual_names else (
                qual_names.index('rq') if 'rq' in qual_names else (
                    qual_names.index('q2') if name in {'nuc_sr', 'tf_sr'} and 'q2' in qual_names else -1
                )
            )
        else:
            edge_l_idx = edge_r_idx = -1

        ivs = []
        layer_intervals = []
        layer_source_intervals = []
        # (query start, query end, length, AQ offset, annotation name, call index) per interval, in SEQ-frame start
        # order, built only for the intervals the loop walks.
        parsed_intervals = _MASection(
            parsed, intervals_str, section_aq, n_qual_per if include_qualities else 0,
            annotation_names, section_ann, read_length if flip_molecular_reverse else 0,
            raw_arrays=(raw_starts, raw_ends, raw_lengths) if raw_starts is not None else None,
        )

        query_positions = []
        if not callable(query_interval_to_ref):
            for (q_start, q_end, _l, _qstart, _ann, _k) in parsed_intervals:
                query_positions.extend([q_start, q_end - 1])

        if parsed_intervals and not callable(query_interval_to_ref):
            query_to_ref_many = getattr(coord_mapper, "query_to_ref_many", None)
            if callable(query_to_ref_many):
                mapped_positions = query_to_ref_many(query_positions)
            else:
                mapped_positions = [
                    coord_mapper.query_to_ref(query_pos)
                    for query_pos in query_positions
                ]
        else:
            mapped_positions = []

        # Batched sections walk only the intervals that can reach the region (the rest would be skipped below);
        # "present" (mapped before viewport clipping) is decided over every interval.
        plan = (_ma_region_plan(coord_mapper, parsed_intervals, region_start, region_end, name in NUC_ENVELOPE_GROUPS)
                if callable(query_interval_to_ref) else None)
        if plan is not None:
            walk, aligned_spans, any_present = plan
            if present_names is not None and any_present:
                present_names.add(name)
        else:
            walk, aligned_spans = range(len(parsed_intervals)), None
        layer_annotation_names = []
        layer_calls = []
        keep_source_intervals = keep_source or "fi" in qual_names
        skip_here = skip_query_spans if skip_query_spans and name in skip_span_layers else None
        fast = None
        if (plan is not None and call_meta is None
                and not (flip_molecular_reverse and name == "nucpatch")):
            if aq_array is None and include_qualities and n_qual_per > 0:
                aq_array = _aq_array(aq_values, aq_list)
            fast = _ma_fast_section(
                parsed_intervals, walk, aligned_spans, region_start, region_end, aq_array,
                n_qual_per if include_qualities else 0, keep_source_intervals,
                (edge_l_idx, edge_r_idx) if flip_molecular_reverse else None,
                skip_here=skip_here, name=name,
                skipped_in_region=skipped_in_region, skipped_spans=skipped_spans,
            )
        if fast is not None:
            layer_intervals, layer_source_intervals, layer_annotation_names, qualities = fast
            if not layer_intervals:
                continue
        else:
            if aq_list is None and include_qualities and n_qual_per > 0:
                aq_list = list(aq_values) if aq_values is not None else []
            for interval_index in walk:
                query_start, query_end, l, qual_start, ann_name, call_index = parsed_intervals[interval_index]
                if callable(query_interval_to_ref):
                    ref_start, ref_end = (aligned_spans[interval_index] if aligned_spans is not None
                                          else query_interval_to_ref(query_start, query_end - 1))
                    if (ref_start is None or ref_end is None) and name in NUC_ENVELOPE_GROUPS:
                        # A nucleosome mark with no aligned base (inside an insertion or a clip): drawn as the nearest
                        # aligned base, as fiberhmm-scan gives it a zero-width envelope there (_ref_envelope).
                        ref_start, ref_end = _nearest_aligned_base(coord_mapper, query_start, query_end)
                    if ref_start is None or ref_end is None:
                        continue
                else:
                    ref_start = mapped_positions[interval_index * 2]
                    ref_end = mapped_positions[interval_index * 2 + 1]
                    if ref_start is None:
                        continue
                    if ref_end is not None:
                        ref_end += 1
                    else:
                        ref_end = ref_start + l

                if present_names is not None and ref_end > ref_start:
                    present_names.add(name)
                cs = max(ref_start, region_start)
                ce = min(ref_end, region_end)
                if ce <= cs:
                    continue
                if skip_here and (query_start, query_end) in skip_here:
                    if skipped_in_region is not None:
                        skipped_in_region.append(name)
                    if skipped_spans is not None:
                        skipped_spans.append([int(cs), int(ce)])
                    continue
                interval = [int(cs - region_start), int(ce - region_start), int(l)]
                if call_meta is not None:
                    layer_calls.append([f"MA{section_index}:{call_index}",
                                        *seq_span_to_molecular(query_start, query_end, *call_meta)])
                source_interval = [
                    int(ref_start - region_start),
                    int(ref_end - region_start),
                    int(l),
                ] if keep_source_intervals else None
                if include_qualities and n_qual_per > 0:
                    qual_slice = list(aq_list[qual_start:qual_start + n_qual_per])
                    # Reverse molecular read: molecular-left is genomic-right.
                    if (flip_molecular_reverse and edge_l_idx >= 0 and edge_r_idx >= 0
                            and edge_l_idx < len(qual_slice) and edge_r_idx < len(qual_slice)):
                        qual_slice[edge_l_idx], qual_slice[edge_r_idx] = (
                            qual_slice[edge_r_idx], qual_slice[edge_l_idx])
                    if flip_molecular_reverse and name == "nucpatch" and len(qual_slice) > 2:
                        from services.nuc.layers import flip_patch_flags
                        qual_slice[2] = flip_patch_flags(qual_slice[2])
                    ivs.append((interval, source_interval, qual_slice, ann_name))
                else:
                    layer_intervals.append(interval)
                    if keep_source_intervals:
                        layer_source_intervals.append(source_interval)
                    layer_annotation_names.append(str(ann_name or ""))

            if not ivs and not layer_intervals:
                continue

            if include_qualities and n_qual_per > 0:
                layer_intervals = [x[0] for x in ivs]
                if keep_source_intervals:
                    layer_source_intervals = [x[1] for x in ivs]
                layer_annotation_names = [str(x[3] or "") for x in ivs]
                qualities = [
                    [int(x[2][i]) if i < len(x[2]) else 0 for x in ivs]
                    for i in range(n_qual_per)
                ]
            else:
                qualities = None

        if name == "nucsz" and qualities is not None and len(qual_names) == 4 and qual_names[1] == "named":
            # FiberHMM before 3.2.0: a named-class byte second. Named classes were removed (owner, 20 Nov 2026):
            # the byte is dropped here, so no picker, gate or rule can read it (nuc/sizebytes.py).
            qualities = [qualities[0], qualities[2], qualities[3]]
            qual_names = ["coarse", "posterior", "z"]
        layer_payload = {
            "intervals": layer_intervals,
            "qualities": qualities,
            "quality_names": qual_names if include_qualities and n_qual_per > 0 else [],
        }
        if keep_source_intervals:
            # Unclipped bounds are needed only to keep family identity stable
            # at viewport edges; avoid doubling every ordinary layer payload.
            layer_payload["source_intervals"] = layer_source_intervals
        if any(layer_annotation_names):
            layer_payload["annotation_names"] = layer_annotation_names
            layer_payload["circular_ids"] = layer_annotation_names
        if call_meta is not None:
            layer_payload["_fiberbrowser_calls"] = layer_calls

        if (family_contracts or {}).get(name,{}).get('fq','').startswith('zero_unavailable'):
            layer_payload['family_confidence_kind']='unavailable'
        if want_strand_layer:
            copy = {key: (list(value) if isinstance(value, list) else value) for key, value in layer_payload.items()}
            if strand_layer in layers:
                _merge_layer_sections(layers[strand_layer], copy)
            else:
                layers[strand_layer] = copy
        if include_set is not None and name not in include_set:
            continue
        if name in layers:
            _merge_layer_sections(layers[name], layer_payload)
        else:
            layers[name] = layer_payload

    return layers


# fiberhmm-scan nucleosome groups keep marks with no aligned base at the nearest aligned base (CONTRACTS §6.2).
NUC_ENVELOPE_GROUPS = frozenset({"nucsz", "nucseg", "nucreg", "nucpatch"})


def _nearest_aligned_base(coord_mapper, query_start: int, query_end: int):
    """(ref, ref + 1) at the aligned base nearest a SEQ span's midpoint (block boundaries, as FiberHMM's
    ``_ref_envelope``), or (None, None) when the record has no aligned base."""
    starts = getattr(coord_mapper, "_aligned_starts", None)
    ends = getattr(coord_mapper, "_aligned_ends", None)
    offsets = getattr(coord_mapper, "_aligned_offsets", None)
    if not starts or ends is None or offsets is None:
        return None, None
    mid = (query_start + query_end) / 2.0
    best = None
    for q0, q1, off in zip(starts, ends, offsets):
        for q in (q0, q1 - 1):
            d = abs(q - mid)
            if best is None or d < best[0]:
                best = (d, q + off)
    p = int(best[1])
    return p, p + 1


def seq_span_to_molecular(seq_start: int, seq_end: int, read_length: int, lead_hard_clip: int,
                          is_reverse: bool) -> list:
    """A half-open SEQ-frame query span as a half-open molecular span (the
    original read, hard clips included; reverse records count from the read's
    other end)."""
    a, b = int(seq_start) + int(lead_hard_clip), int(seq_end) + int(lead_hard_clip)
    if is_reverse:
        return [int(read_length) - b, int(read_length) - a]
    return [a, b]


def _merge_layer_sections(existing: Dict, section: Dict) -> None:
    """Merge a later MA section of the same type (same quality spec) into ``existing``.

    Intervals and every list parallel to them (quality tracks, annotation
    names / circular ids, unclipped source intervals) are concatenated and
    re-sorted together by genomic position.
    """
    old_n = len(existing.get("intervals") or [])
    new_n = len(section.get("intervals") or [])
    intervals = list(existing.get("intervals") or []) + list(section.get("intervals") or [])
    order = sorted(range(len(intervals)), key=lambda i: (intervals[i][0], intervals[i][1]))
    existing["intervals"] = [intervals[i] for i in order]

    if existing.get("qualities") is not None and section.get("qualities") is not None:
        existing["qualities"] = [
            [(list(old) + list(new))[i] for i in order]
            for old, new in zip(existing["qualities"], section["qualities"])
        ]

    if "source_intervals" in existing or "source_intervals" in section:
        old_sources = list(existing.get("source_intervals") or []) if "source_intervals" in existing else []
        new_sources = list(section.get("source_intervals") or []) if "source_intervals" in section else []
        # A side without unclipped bounds uses its clipped intervals.
        if len(old_sources) != old_n:
            old_sources = [list(iv) for iv in intervals[:old_n]]
        if len(new_sources) != new_n:
            new_sources = [list(iv) for iv in intervals[old_n:]]
        sources = old_sources + new_sources
        existing["source_intervals"] = [sources[i] for i in order]

    old_names = list(existing.get("annotation_names") or [""] * old_n)
    new_names = list(section.get("annotation_names") or [""] * new_n)
    names = old_names + new_names
    if any(names):
        merged_names = [names[i] for i in order]
        existing["annotation_names"] = merged_names
        existing["circular_ids"] = merged_names

    if "_fiberbrowser_calls" in existing or "_fiberbrowser_calls" in section:
        calls = (list(existing.get("_fiberbrowser_calls") or [None] * old_n)
                 + list(section.get("_fiberbrowser_calls") or [None] * new_n))
        existing["_fiberbrowser_calls"] = [calls[i] for i in order]


def generate_msp_from_nuc_gaps(intervals, min_nuc_size: int = 90) -> List:
    """Generate MSP intervals from gaps between adjacent nucleosomes.

    TF-sized footprints inside the linker should not break the MSP/FIRE span:
    infer nucs first, then take the remaining gap between consecutive nucs.
    """
    msp_intervals = []
    nuc_intervals = [
        [int(iv[0]), int(iv[1]), int(iv[2])]
        for iv in intervals or []
        if len(iv) >= 3 and int(iv[2]) >= min_nuc_size
    ]
    nuc_intervals.sort(key=lambda iv: (iv[0], iv[1]))
    for prev, cur in zip(nuc_intervals, nuc_intervals[1:]):
        gs = prev[1]
        ge = cur[0]
        if ge > gs:
            msp_intervals.append([gs, ge, ge - gs])
    return msp_intervals


def _split_quality_payload(indices: list[int], quality_names=None, qualities=None):
    if not indices or not quality_names or not qualities:
        return None, []

    out_qualities = []
    out_names = []
    for qname, qarr in zip(quality_names, qualities):
        if not qarr:
            continue
        values = [int(qarr[i]) if i < len(qarr) else 0 for i in indices]
        out_names.append(str(qname))
        out_qualities.append(values)

    return (out_qualities if out_qualities else None), out_names


def infer_legacy_layers_from_intervals(
    intervals,
    *,
    quality_names=None,
    qualities=None,
    nuc_min_size: int = 90,
    infer_tf: bool = True,
    infer_nuc: bool = True,
    infer_msp: bool = True,
) -> Dict[str, Dict]:
    """Infer canonical layers from legacy footprint intervals.

    Legacy BAM/BigBed payloads store one primary footprint stream. We split it
    into TF-sized footprints (< cutoff), nucleosomes (>= cutoff), and MSP/FIRE
    intervals as any inter-footprint gap whose two flanking footprints are both
    nucleosome-sized.
    """
    cutoff = max(1, int(nuc_min_size or 90))
    tf_intervals = []
    tf_indices: list[int] = []
    nuc_intervals = []
    nuc_indices: list[int] = []
    footprint_index = 0

    for iv in intervals or []:
        if len(iv) < 3 or iv[2] <= 0:
            continue
        if iv[2] >= cutoff:
            nuc_intervals.append(iv)
            nuc_indices.append(footprint_index)
        else:
            tf_intervals.append(iv)
            tf_indices.append(footprint_index)
        footprint_index += 1

    layers: Dict[str, Dict] = {}
    if infer_tf and tf_intervals:
        tf_qualities, tf_qnames = _split_quality_payload(tf_indices, quality_names, qualities)
        layers["tf"] = {
            "intervals": tf_intervals,
            "qualities": tf_qualities,
            "quality_names": tf_qnames,
        }
    if infer_nuc and nuc_intervals:
        nuc_qualities, nuc_qnames = _split_quality_payload(nuc_indices, quality_names, qualities)
        layers["nuc"] = {
            "intervals": nuc_intervals,
            "qualities": nuc_qualities,
            "quality_names": nuc_qnames,
        }
    if infer_msp:
        msp_intervals = generate_msp_from_nuc_gaps(intervals or [], min_nuc_size=cutoff)
        if msp_intervals:
            layers["msp"] = {
                "intervals": msp_intervals,
                "qualities": None,
                "quality_names": [],
            }

    return layers


def build_legacy_layers(intervals,
                        fp_quality_list, lq_quality_list, rq_quality_list,
                        fire_intervals,
                        region_start: int, region_end: int,
                        *,
                        infer_layers: bool = True,
                        nuc_min_size: int = 90,
                        include_qualities: bool = True,
                        infer_tf: bool = True,
                        infer_nuc: bool = True,
                        infer_msp: bool = True,
                        fire_sizes=None,
                        fire_qualities_available=None) -> Dict[str, Dict]:
    """Build layers dict from legacy tag-convention data."""
    _ = (region_start, region_end)
    layers: Dict[str, Dict] = {}

    if infer_layers:
        quality_names = []
        qualities = []
        if include_qualities and fp_quality_list:
            quality_names.append("nq")
            qualities.append(fp_quality_list)
        if include_qualities and lq_quality_list:
            quality_names.append("lq")
            qualities.append(lq_quality_list)
        if include_qualities and rq_quality_list:
            quality_names.append("rq")
            qualities.append(rq_quality_list)
        layers.update(
            infer_legacy_layers_from_intervals(
                intervals,
                quality_names=quality_names,
                qualities=qualities,
                nuc_min_size=nuc_min_size,
                infer_tf=infer_tf,
                infer_nuc=infer_nuc,
                infer_msp=infer_msp,
            )
        )

    if fire_intervals:
        has_qual = include_qualities and (
            any(iv[2] not in (0, 128) for iv in fire_intervals)
            if fire_qualities_available is None else fire_qualities_available
        )
        # Explicit as/al/aq accessibility tags win over inferred nucleosome gaps.
        layers["msp"] = {
            "intervals": [[iv[0], iv[1], fire_sizes[i] if fire_sizes is not None else iv[1] - iv[0]]
                          for i, iv in enumerate(fire_intervals)],
            "qualities": [[iv[2] for iv in fire_intervals]] if has_qual else None,
            "quality_names": ["aq"] if has_qual else [],
        }

    return layers
