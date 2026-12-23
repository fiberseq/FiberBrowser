"""A fast, clear-only screen for the terminal-gap rule (Hide terminal gaps / Max gap), and a verdict cache.

The read loader (``compact_read_loader``) decides which records Max gap leaves out, and
``signal_bam_input.terminal_gap_rejected`` asks it, record by record. That full decode costs about 0.5 ms a record,
which made a whole-chromosome coverage request ten times slower than without Max gap (audit 63, fix/fb-314).

``GapScreen.clears(read)`` proves cheaply that the loader keeps a record; it never says a record is rejected. A
record it cannot clear goes to the loader (or to a verdict the loader recorded before), so the loader stays the only
place a record is rejected and a cleared record is one the loader keeps. Rejections are rare (none of 31,922 HG002
records at 500 bp; 188 of 50,921 fly chr4 records), so nearly every record is cleared.

Why a clearance is safe (the loader's gap load: ``signal_bam_input._GAP_LOAD``, no read-end drop):

- An unmapped or secondary record is never judged.
- A supplementary is exempt at Min footprint quality 0 (``evidence_only_segment``); only a quality floor above 0
  can leave one out (``quality_emptied``).
- A record with no MA/Ma and no ns/nl or as/al tags has no footprints: the loader keeps it as a neutral row.
- A record with a spec MA (``bam_tags.ma_tag_is_spec``) and no quality floor: when the loader judges it, its first
  call is at or left of the MA call extent's start and its last call at or right of its end
  (``terminal_gap_rejects`` takes the min / max with ``ma_footprint_call_extent``). That extent is bounded by any one
  footprint call (nuc / tf / fp_v2) mapped through the CIGAR, because the aligned-base projection is monotone. So
  one call within Max gap of each alignment end clears the record. Only the first and last call written in each
  footprint section are tried, and only through the CIGAR operations near them (``aligned_span``); when they do not
  clear it (a call in a long clip), the loader's own ``ma_footprint_call_extent`` does.

Anything unusual (a quality floor, legacy tags without MA, a section head with two strand characters, an interval
body that is not plain ``start-length`` integers) is not cleared and goes to the loader.
"""
from __future__ import annotations

import os
import re
import threading
from collections import OrderedDict
from operator import itemgetter

_FOOTPRINT_TYPES = ('nuc', 'tf', 'fp_v2')   # compact_read_loader._MA_FOOTPRINT_TYPES
_PLAIN_BODY_RE = re.compile(r'\A\d{1,17}-\d{1,17}(?:,\d{1,17}-\d{1,17})*\Z', re.ASCII)
_CIGAR_LEN = itemgetter(1)
_CIGAR_CLIPS = (4, 5)
_CIGAR_ALIGNED = (0, 7, 8)


def aligned_span(cigartuples, ref_start: int, ref_end: int, query_total: int, query_start: int, query_end: int):
    """``models.domain.CigarCoordMapper(cigartuples, ref_start).aligned_query_interval_to_ref(query_start,
    query_end)`` (inclusive query span; half-open reference result, or ``(None, None)``), walking only the CIGAR
    operations from the nearer read end. ``ref_end`` / ``query_total``: where the walk from the right starts (the
    alignment's reference end and its query length without hard clips)."""
    if query_end < query_start or not cigartuples:
        return None, None
    first = last = None   # (index, block query start / end, ref offset)
    if 2 * query_start < query_total:
        q, r, i = 0, ref_start, 0
        for op, n in cigartuples:
            if op == 0 or op == 7 or op == 8:
                if n > 0:
                    if q > query_end:
                        break
                    if first is None and q + n > query_start:
                        first = (i, q, r - q)
                    last = (i, q + n, r - q)
                    i += 1
                q += n
                r += n
            elif op == 1 or op == 4:
                q += n
            elif op == 2 or op == 3:
                r += n
    else:
        q, r, i = query_total, ref_end, 0
        for op, n in reversed(cigartuples):
            if op == 0 or op == 7 or op == 8:
                if n > 0:
                    if q <= query_start:
                        break
                    i -= 1
                    if last is None and q - n <= query_end:
                        last = (i, q, r - q)
                    if last is not None:
                        first = (i, q - n, r - q)
                q -= n
                r -= n
            elif op == 1 or op == 4:
                q -= n
            elif op == 2 or op == 3:
                r -= n
    if first is None or last is None or first[0] > last[0]:
        return None, None
    return max(query_start, first[1]) + first[2], min(query_end + 1, last[1]) + last[2]


def _plain_body(body: str) -> bool:
    """Whether an MA interval body is only ``start-length`` decimal integers joined by commas (a subset of what
    ``bam_tags._MA_BODY_RE`` takes)."""
    if not body:
        return True
    return _PLAIN_BODY_RE.match(body) is not None


def _token_span(token: str, read_length: int, flip: bool):
    start, length = token.split('-')
    q_start = int(start) - 1
    q_end = q_start + int(length)
    if flip:
        return read_length - q_end, read_length - q_start
    return q_start, q_end


_last_parse = (None, None)     # one-slot memo (MA text, sections), swapped whole (threads): the two screens
                               # read one record in turn


def _sections(ma: str):
    """An MA/Ma value's sections as ``(name, strand char, quality spec, body, AQ offset, calls)``, AQ offsets
    stepped as ``bam_tags.ma_call_arrays`` steps them; None unless the value is a read length and plain sections
    (every head with one strand character, every body ``start-length`` integers: a subset of
    ``bam_tags.ma_tag_is_spec``). Raises on a read length that is not an integer."""
    global _last_parse
    memo = _last_parse
    if memo[0] == ma:
        return memo[1]
    pieces = ma.split(';')
    int(pieces[0])
    out = []
    cursor = 0
    for section in pieces[1:]:
        if not section:
            continue
        head, colon, body = section.partition(':')
        if not colon or (head.count('+') + head.count('-') + head.count('.')) != 1 or not _plain_body(body):
            out = None
            break
        strand_idx = next(i for i in (head.find('+'), head.find('-'), head.find('.')) if i >= 0)
        qualspec = head[strand_idx + 1:]
        calls = body.count(',') + 1 if body else 0
        out.append((head[:strand_idx], head[strand_idx], qualspec, body, cursor, calls))
        cursor += len(qualspec) * calls
    _last_parse = (ma, out)
    return out


class GapScreen:
    """The clear-only screen for one BAM's records (its header decides MA frames and consensus contracts, as in the
    loader)."""

    def __init__(self, header):
        from services.bam_tags import bam_consensus_contracts, bam_ma_group_frame, ma_group_frame
        self.frame = bam_ma_group_frame(header)
        self.contracts = bam_consensus_contracts(header) or {}
        self._ma_group_frame = ma_group_frame

    def clears(self, read, threshold: int, min_fp_quality: int = 0) -> bool:
        """True when the loader's gap load certainly keeps ``read`` at Max gap ``threshold`` and Min footprint
        quality ``min_fp_quality``; False when it cannot tell (the loader decides)."""
        try:
            return self._clears(read, int(threshold), int(min_fp_quality or 0))
        except Exception:
            return False

    def _clears(self, read, threshold, min_fp_quality):
        if threshold <= 0 or read.is_unmapped or read.is_secondary:
            return True
        if read.is_supplementary:
            return min_fp_quality <= 0
        from services.compact_read_loader import _read_ma_tags
        ma_tags = _read_ma_tags(read, self.frame)
        if ma_tags is None:
            from services.bam_tags import interval_tag_pair
            return (interval_tag_pair(read, "ns", "nl")[0] is None
                    and interval_tag_pair(read, "as", "al")[0] is None)
        ma = ma_tags[0]
        if not isinstance(ma, str):
            return False
        sections = _sections(ma)
        if sections is None:
            return False        # every section must pass ma_tag_is_spec; anything unusual is left to the loader
        read_length = read.query_length or 0
        is_reverse = read.is_reverse
        group_frame = self._ma_group_frame(ma_tags[3])
        spec_by_name = {}
        candidates = []
        # Min footprint quality > 0: the record must not be one the quality floor empties (quality_emptied). Its
        # footprints are the MA nuc calls (ma_call_arrays) and their quality the first AQ byte of each: one at or
        # above the floor, or no complete quality bytes, and it is not. AQ offsets as ma_call_arrays steps them.
        nuc_rows = []           # (AQ offset of the section, bytes per call, calls)
        for name, strand, qualspec, body, base, calls in sections:
            if not name or spec_by_name.setdefault(name, qualspec) != qualspec:
                continue
            if name == 'nuc':
                nuc_rows.append((base, len(qualspec), calls))
            if name not in _FOOTPRINT_TYPES or not body:
                continue
            molecular = (group_frame.is_molecular(name, strand)
                         or self.contracts.get(name, {}).get("coordinates") == _consensus_molecular())
            flip = bool(molecular and is_reverse and read_length)
            comma = body.find(',')
            if comma < 0:
                candidates.append(_token_span(body, read_length, flip))
            else:
                candidates.append(_token_span(body[:comma], read_length, flip))
                candidates.append(_token_span(body[body.rfind(',') + 1:], read_length, flip))
        if not candidates:
            return False
        if min_fp_quality > 0 and not self._quality_floor_leaves_a_call(ma_tags[1], nuc_rows, min_fp_quality):
            return False
        ref_start, ref_end = read.reference_start, read.reference_end
        cigar = read.cigartuples
        query_total = read.infer_query_length() or 0
        lead_ok = trail_ok = False
        for q_start, q_end in candidates:
            r_start, r_end = aligned_span(cigar, ref_start, ref_end, query_total, q_start, q_end - 1)
            if r_start is None or r_end is None:
                continue
            lo, hi = max(r_start, ref_start), min(r_end, ref_end)
            if hi <= lo:
                continue
            lead_ok = lead_ok or lo - ref_start <= threshold
            trail_ok = trail_ok or ref_end - hi <= threshold
            if lead_ok and trail_ok:
                return True
        # The first or last call written may lie in a clip (a long soft clip on ONT reads): then the loader's own
        # call extent (ma_footprint_call_extent: the leftmost and rightmost calls that map), on the same MA, CIGAR
        # and header frame, decides.
        from models.domain import CigarCoordMapper
        from services.compact_read_loader import ma_footprint_call_extent
        extent = ma_footprint_call_extent(ma_tags, CigarCoordMapper(cigar, ref_start), ref_start, ref_end,
                                          read_length=read_length, is_reverse=is_reverse,
                                          family_contracts=self.contracts)
        return extent is not None and extent[0] - ref_start <= threshold and ref_end - extent[1] <= threshold


    @staticmethod
    def _quality_floor_leaves_a_call(aq, nuc_rows, min_fp_quality) -> bool:
        """Whether the record's footprints (its MA nuc calls) are not all below ``min_fp_quality``; False when it
        has no nuc call (its footprints then come from elsewhere: left to the loader)."""
        if not nuc_rows or not sum(calls for _base, _n, calls in nuc_rows):
            return False
        try:
            aq = list(aq) if aq is not None else []
        except TypeError:
            aq = []
        firsts = []
        for base, n_qual, calls in nuc_rows:
            if not calls:
                continue
            if not n_qual or base + calls * n_qual > len(aq):
                return True     # a call without its quality bytes: no qualities, nothing for the floor to empty
            firsts.append(max(aq[base:base + calls * n_qual:n_qual]))
        return max(firsts) >= min_fp_quality


def footprints_at_least(read, threshold: int, min_fp_quality: int = 0) -> bool:
    """True when the record certainly has ``threshold`` or more footprint calls as Min footprints counts them
    (``bam_tags.record_footprint_count`` at ``min_fp_quality``: its MA nuc calls that place on the reference, of at
    least that quality); False when it cannot tell (the exact count decides). Clear-only, like the gap screen:
    counted are only nuc calls whose start lies inside the aligned span, on CIGAR shapes where
    ``bam_tags._mapped_legacy_count`` counts exactly those (and maybe more); only as many calls as needed are read."""
    try:
        return _footprints_at_least(read, int(threshold), int(min_fp_quality or 0))
    except Exception:
        return False


def _cigar_fast_mapped_shape(read):
    """If the read's CIGAR matches ``bam_tags._mapped_legacy_count``'s fast-path shape
    (aligned op right inside clips, >0 aligned blocks, not single aligned block with insertions,
    no zero-length op), return ``(aligned_blocks, query_alignment_start, query_alignment_end)``;
    else None."""
    cigar = getattr(read, "cigartuples", None)
    if not cigar or not hasattr(read, "get_cigar_stats"):
        return None
    nc = len(cigar)
    i = 0
    while i < nc and cigar[i][0] in _CIGAR_CLIPS:
        i += 1
    if i >= nc or cigar[i][0] not in _CIGAR_ALIGNED:
        return None
    j = nc - 1
    while j >= 0 and cigar[j][0] in _CIGAR_CLIPS:
        j -= 1
    if cigar[j][0] not in _CIGAR_ALIGNED:
        return None
    if 0 in map(_CIGAR_LEN, cigar):
        return None
    blocks = read.get_cigar_stats()[1]
    aligned_blocks = int(blocks[0] + blocks[7] + blocks[8])
    if aligned_blocks == 0 or (aligned_blocks == 1 and blocks[1]):
        return None
    return aligned_blocks, read.query_alignment_start, read.query_alignment_end


def _footprints_at_least(read, threshold, min_fp_quality):
    if threshold <= 0:
        return True
    has_tag = getattr(read, "has_tag", None)
    if not callable(has_tag):
        return False
    has_ma = has_tag("MA")
    has_ma_lo = has_tag("Ma")
    if not has_ma and not has_ma_lo:
        return False
    from services.bam_tags import MA_ALL_MOLECULAR, _record_ma_context, ma_group_frame, ma_tag_is_spec
    frame, contracts = _record_ma_context(read)
    if has_ma:
        ma_val = read.get_tag("MA")
        if has_ma_lo and not ma_tag_is_spec(str(ma_val)):
            ma_val = read.get_tag("Ma")
            aq_val = read.get_tag("Aq") if (min_fp_quality > 0 and has_tag("Aq")) else None
            tag_frame = MA_ALL_MOLECULAR
        else:
            aq_val = read.get_tag("AQ") if (min_fp_quality > 0 and has_tag("AQ")) else None
            tag_frame = frame
    else:
        ma_val = read.get_tag("Ma")
        aq_val = read.get_tag("Aq") if (min_fp_quality > 0 and has_tag("Aq")) else None
        tag_frame = MA_ALL_MOLECULAR
    if not isinstance(ma_val, str):
        return False
    sections = _sections(ma_val)
    if sections is None:
        return False
    shape = _cigar_fast_mapped_shape(read)
    if shape is None:
        return False
    _aligned_blocks, first, last = shape
    read_length = read.query_length or 0
    group_frame = ma_group_frame(tag_frame)
    contracts = contracts or {}
    spec_by_name = {}
    nuc = []                # (body, AQ offset, bytes per call, calls, flip)
    total_nuc = 0
    for name, strand, qualspec, body, base, calls in sections:
        if not name or spec_by_name.setdefault(name, qualspec) != qualspec or name != 'nuc':
            continue
        molecular = (group_frame.is_molecular(name, strand)
                     or contracts.get(name, {}).get("coordinates") == _consensus_molecular())
        nuc.append((body, base, len(qualspec), calls, bool(molecular and read.is_reverse and read_length)))
        total_nuc += calls
    if not total_nuc:
        return False        # no nuc call: the count comes from elsewhere
    if total_nuc < threshold:
        return False
    aq = None
    if min_fp_quality > 0:
        if aq_val is not None:
            try:
                aq = memoryview(aq_val) if isinstance(aq_val, (bytes, bytearray)) else aq_val
                _ = len(aq)
            except TypeError:
                try:
                    aq = list(aq_val)
                except TypeError:
                    aq = []
        else:
            aq = []
        # ma_call_arrays keeps the qualities only when every call has its bytes; else every call counts.
        if not all(n_qual and base + calls * n_qual <= len(aq) for _b, base, n_qual, calls, _f in nuc if calls):
            aq = None
    count = 0
    for body, base, n_qual, calls, flip in nuc:
        for k, token in enumerate(body.split(',')) if calls else ():
            if aq is not None and aq[base + k * n_qual] < min_fp_quality:
                continue
            q_start, q_end = _token_span(token, read_length, flip)
            if first <= q_start < last:
                count += 1
                if count >= threshold:
                    return True
    return False


def _consensus_molecular():
    from services.bam_tags import CONSENSUS_MOLECULAR_COORDINATES
    return CONSENSUS_MOLECULAR_COORDINATES


# ---------------------------------------------------------------------------------------------------------------
# Verdict cache: the records the loader judged and kept, per file, contig, Max gap and Min footprint quality.
#
# A load notes each primary record it judges and keeps at the terminal-gap test, when that judgement is the gap
# load's: no read-end call dropped, not a lift decode. Display filters (duplicates, sampling, Min footprints, ...)
# only skip records before that test, so "judged and kept" holds for every load. Only keeps are noted, and the cache
# only ever clears a record: a rejection always comes from the loader, which also skips what the request's signal
# filters or a graph lift hide (those records are never rejected). A record no load has judged is not in the cache.
# Records are held as 16-byte digests of their gap_record_key, within one budget over all buckets.

#: Most files x contigs x rules kept, and most records noted over all of them (about 100 bytes each); the least
#: recently used buckets go first.
VERDICT_BUCKETS = 32
VERDICT_BUDGET = 500_000

_verdicts: "OrderedDict[tuple, set]" = OrderedDict()
_verdicts_lock = threading.Lock()
_verdict_total = 0


def file_identity(path):
    """``(real path, size, mtime ns)`` of a local file, or None (a remote source is never cached)."""
    try:
        stat = os.stat(path)
        return os.path.realpath(path), stat.st_size, stat.st_mtime_ns
    except (OSError, TypeError, ValueError):
        return None


def _digest(record_key) -> bytes:
    import hashlib
    return hashlib.blake2b(repr(record_key).encode(), digest_size=16).digest()


def verdict_bucket(identity, chrom, threshold, min_fp_quality, create=False):
    """The kept-record set for one file / contig / Max gap / Min footprint quality (None when absent and not
    ``create``, or the file has no identity)."""
    global _verdict_total
    if identity is None or int(threshold or 0) <= 0:
        return None
    key = (identity, str(chrom), int(threshold), max(0, int(min_fp_quality or 0)))
    with _verdicts_lock:
        bucket = _verdicts.get(key)
        if bucket is not None:
            _verdicts.move_to_end(key)
        elif create:
            bucket = _verdicts[key] = set()
            while len(_verdicts) > VERDICT_BUCKETS:
                _verdict_total -= len(_verdicts.popitem(last=False)[1])
        return bucket


def record_verdict(bucket, record_key, rejected: bool):
    """Note a record the loader judged: kept ones only (a rejection is never served from the cache)."""
    global _verdict_total
    if bucket is None or rejected:
        return
    with _verdicts_lock:
        while _verdict_total >= VERDICT_BUDGET and len(_verdicts) > 1 and next(iter(_verdicts.values())) is not bucket:
            _verdict_total -= len(_verdicts.popitem(last=False)[1])
        if _verdict_total >= VERDICT_BUDGET:
            return
        before = len(bucket)
        bucket.add(_digest(record_key))
        _verdict_total += len(bucket) - before


def verdict_kept(bucket, record_key) -> bool:
    """Whether a load judged this record and kept it."""
    return bucket is not None and _digest(record_key) in bucket


def clear_verdicts():
    global _verdict_total
    with _verdicts_lock:
        _verdicts.clear()
        _verdict_total = 0
