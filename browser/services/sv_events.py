"""Read-derived SV evidence, canonical targets and per-molecule classification.

Coordinates are absolute, zero-based reference positions; q/q_end always use
source BAM SEQ coordinates. Simple I/D records retain the compact t/ref/len/q
schema. Merged replacements also preserve raw_pieces, replaced reference and
alternate query spans; len counts indel bases, excluding matched bridges.
Optional reference normalization retains raw anchors and repeat-placement bounds.

CIGAR or high-quality query-collinear junction evidence confirms membership.
Clips alone are putative; substantial alignments elsewhere make them conflicting,
and competing targets make them ambiguous. Aligned blocks
establish reference. Summaries, splits and lens share the molecule reducer and
retain complete evidence bundles. See docs/reference/sv-evidence.md.
"""
from __future__ import annotations

import contextvars

import bisect
import json
import math
import re
from functools import lru_cache
from typing import Iterable, Optional, Sequence

from services.sv_conflicts import clip_conflict, normalize_conflict_options

SV_MIN_LEN_DEFAULT = 50
SV_MIN_LEN_LOWEST = 10
# Evidence is independent of the glyph/cluster size cutoff.
SV_EVIDENCE_FLOOR = SV_MIN_LEN_LOWEST
SV_MIN_LEN_HIGHEST = 1_000_000
# Within one read, indel pieces of at least this size ...
SV_PIECE_MIN = 10
# ... separated by at most this many aligned reference bp are one event.
SV_MERGE_GAP = 10
SV_SEQ_PREVIEW = 1000
# Allele split / spanning count: a read is informative when its alignment
# reaches this far past both breakpoints.
SV_SPAN_MARGIN = 100
# Clustering tolerance: breakpoints within max(20 bp, 5% of len), lengths within 20%.
SV_BREAKPOINT_TOL_BP = 20
SV_BREAKPOINT_TOL_FRAC = 0.05
SV_LENGTH_TOL_FRAC = 0.20
SV_CLIP_TOL_BP = 20
# An insertion's clipped carriers: the clip's breakpoint lies within
# max(20 bp, min(5% of len, 50 bp)) of the insertion (target-site
# duplications put PacBio clips up to ~30 bp from the CIGAR insertion).
SV_INS_CLIP_TOL_MAX = 50
SV_JUNCTION_MIN_MAPQ = 0  # no MAPQ floor by default (owner, 25 Oct); svDrawing.ts mirrors it

_CIGAR_REF_RE = re.compile(r"(\d+)([MIDNSHP=X])")


def normalize_min_sv_len(value, default: int = SV_MIN_LEN_DEFAULT) -> int:
    """The request's ``min_sv_len`` clamped to the accepted range."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(SV_MIN_LEN_LOWEST, min(SV_MIN_LEN_HIGHEST, number))


def _ge_number_pattern(n: int) -> str:
    """A regex alternation matching the decimal integers >= ``n`` (no leading zeros)."""
    digits = str(n)
    d = len(digits)
    alts = [r"[1-9]\d{%d,}" % d]  # more digits
    for i, c in enumerate(digits):
        k = int(c)
        if k < 9:
            lo = k + 1 if i else max(k + 1, 1)
            alts.append(digits[:i] + (f"[{lo}-9]" if lo < 9 else "9") + r"\d" * (d - i - 1))
    alts.append(digits)
    return "|".join(alts)


@lru_cache(maxsize=32)
def large_indel_regex(n: int):
    """Matches a CIGAR I or D op of at least ``n`` bases."""
    return re.compile(r"(?<!\d)(?:%s)[ID]" % _ge_number_pattern(int(n)))


def has_large_indel(cigarstring: Optional[str], min_len: int) -> bool:
    return bool(cigarstring) and large_indel_regex(int(min_len)).search(cigarstring) is not None


def cigar_ref_len(cigar: str) -> int:
    """Reference bases a CIGAR string covers (M, D, N, =, X)."""
    total = 0
    for length, op in _CIGAR_REF_RE.findall(cigar or ""):
        if op in "MDN=X":
            total += int(length)
    return total


def segment_geometry(cigar: str) -> dict:
    """Query interval in reference-oriented full-molecule coordinates, including H."""
    ops = [(int(n), op) for n, op in _CIGAR_REF_RE.findall(cigar or '')]
    total = sum(n for n, op in ops if op in 'MISH=X')
    left = right = 0
    for n, op in ops:
        if op not in 'SH':
            break
        left += n
    for n, op in reversed(ops):
        if op not in 'SH':
            break
        right += n
    q = 0
    blocks = []
    for n, op in ops:
        if op in 'M=X':
            blocks.append([q, q + n])
        if op in 'MISH=X':
            q += n
    return {'q_start': left, 'q_end': total - right, 'query_length': total,
            'query_blocks': blocks}


def _clip_anchor(read):
    """Stable identity of the alignment that produced a terminal clip."""
    geometry = _array_geometry(_cigar_array(read), with_blocks=False)
    return dict(chrom=read.reference_name, pos=int(read.reference_start),
                cigar_ref_len=int(read.reference_end) - int(read.reference_start),
                strand='-' if read.is_reverse else '+',
                **{k: geometry[k] for k in ('q_start', 'q_end', 'query_length')})


def _cigar_array(read):
    """The read's CIGAR as an (n, 2) int64 array (ops, lengths); None without one."""
    import numpy as np
    from itertools import chain
    cigartuples = read.cigartuples
    if not cigartuples:
        return None
    return np.fromiter(chain.from_iterable(cigartuples), dtype=np.int64,
                       count=2 * len(cigartuples)).reshape(-1, 2)


def _array_geometry(cig, *, with_blocks: bool = True) -> dict:
    """``segment_geometry`` of a CIGAR array (identical values)."""
    import numpy as np
    if cig is None or not len(cig):
        return segment_geometry('') if with_blocks else {'q_start': 0, 'q_end': 0, 'query_length': 0}
    ops, lengths = cig[:, 0], cig[:, 1]
    query_ops = (ops <= 1) | (ops == 4) | (ops == 5) | (ops == 7) | (ops == 8)  # M I S H = X
    total = int(lengths[query_ops].sum())
    left = right = 0
    n = len(cig)
    i = 0
    while i < n and ops[i] in (4, 5):
        left += int(lengths[i])
        i += 1
    j = n - 1
    while j >= 0 and ops[j] in (4, 5):
        right += int(lengths[j])
        j -= 1
    out = {'q_start': left, 'q_end': total - right, 'query_length': total}
    if with_blocks:
        q = np.concatenate(([0], np.cumsum(np.where(query_ops, lengths, 0))[:-1]))
        aligned = (ops == 0) | (ops == 7) | (ops == 8)
        starts = q[aligned]
        out['query_blocks'] = np.stack((starts, starts + lengths[aligned]), axis=1).tolist()
    return out


def _array_aligned_blocks(cig, reference_start: int) -> list:
    """Reference blocks supporting the reference allele (see alignment_evidence)."""
    import numpy as np
    if cig is None or not len(cig):
        return []
    ops, lengths = cig[:, 0], cig[:, 1]
    cover = (ops == 0) | (ops == 7) | (ops == 8) | ((ops == 2) & (lengths <= SV_EVIDENCE_FLOOR))
    if not cover.any():
        return []
    advances = (ops == 0) | (ops == 7) | (ops == 8) | (ops == 2) | (ops == 3)
    ref = reference_start + np.concatenate(([0], np.cumsum(np.where(advances, lengths, 0))[:-1]))
    starts = ref[cover]
    ends = starts + lengths[cover]
    # Covered ops merge unless a large deletion or a skip moved the reference between them.
    new = np.concatenate(([True], starts[1:] != ends[:-1]))
    last = np.concatenate((new[1:], [True]))
    return np.stack((starts[new], ends[last]), axis=1).tolist()


def alignment_evidence(read, *, query_blocks: bool = True, cigar=None) -> dict:
    """Small sequence-free alignment metadata shared by every SV consumer.

    ``query_blocks=False`` leaves the record's own segment without its query
    blocks. Conflict checks read a segment's blocks only against another
    alignment's clip (never the segment's own: ``clip_conflict`` skips the
    anchor), so a molecule with one alignment never uses them. ``cigar``: the
    read's ``_cigar_array`` when the caller already built it."""
    cig = _cigar_array(read) if cigar is None else cigar
    geometry = _array_geometry(cig, with_blocks=query_blocks)
    hard_left = int(cig[0, 1]) if cig is not None and len(cig) and cig[0, 0] == 5 else 0
    segment = {'chrom': read.reference_name, 'pos': int(read.reference_start),
               'cigar_ref_len': int(read.reference_end) - int(read.reference_start),
               'strand': '-' if read.is_reverse else '+', 'mapq': int(read.mapping_quality), **geometry}
    segments = [segment]
    if read.has_tag('SA'):
        segments.extend(parse_sa_tag(read.get_tag('SA'), read_reverse=read.is_reverse))
    blocks = _array_aligned_blocks(cig, int(read.reference_start))
    return {'aligned_blocks': blocks, 'sv_segments': segments, 'supplementary': bool(read.is_supplementary),
            'sequence_span': [hard_left, hard_left + int(read.query_length or 0)]}


def parse_sa_tag(sa: str, *, supplementary: bool = False, read_reverse: Optional[bool] = None) -> list[dict]:
    """The SA tag's segments as ``t: 'SA'`` events (``pos`` 0-based).
    ``same_strand``: the segment aligns on the read's own strand (a deletion's
    split read does; an inversion's does not)."""
    out = []
    for entry in (sa or "").split(";"):
        if not entry:
            continue
        parts = entry.split(",")
        if len(parts) < 6:
            continue
        chrom, pos, strand, cigar, mapq, nm = parts[:6]
        try:
            out.append({
                "t": "SA",
                "chrom": chrom,
                "pos": int(pos) - 1,
                "strand": "-" if strand == "-" else "+",
                "mapq": int(mapq),
                "nm": int(nm),
                "cigar_ref_len": cigar_ref_len(cigar),
                **segment_geometry(cigar),
                "supp": bool(supplementary),
                **({} if read_reverse is None else {"same_strand": (strand == "-") == bool(read_reverse)}),
            })
        except ValueError:
            continue
    return out


def _clip_events(read, min_len: int) -> list[dict]:
    """Clips of at least ``min_len`` at either alignment end. Soft clips come
    from pysam's C-level alignment bounds; the CIGAR list is only built when
    the read has hard clips (rare on primary alignments)."""
    seq_len = int(read.query_length or 0)
    soft_left = int(read.query_alignment_start or 0)
    soft_right = max(0, seq_len - int(read.query_alignment_end or 0))
    hard_left = hard_right = 0
    try:
        hard_total = int(read.infer_read_length() or seq_len) - seq_len
    except Exception:
        hard_total = 0
    if hard_total > 0:
        cig = read.cigartuples or []
        i = 0
        while i < len(cig) and cig[i][0] in (4, 5):
            if cig[i][0] == 5:
                hard_left += cig[i][1]
            i += 1
        j = len(cig) - 1
        while j > i and cig[j][0] in (4, 5):
            if cig[j][0] == 5:
                hard_right += cig[j][1]
            j -= 1
    events = []
    if soft_left + hard_left >= min_len:
        ev = {"t": "S", "side": "L", "ref": int(read.reference_start), "len": soft_left + hard_left, "q": 0}
        if hard_left:
            ev["h"] = 1
        events.append(ev)
    if soft_right + hard_right >= min_len:
        ev = {"t": "S", "side": "R", "ref": int(read.reference_end), "len": soft_right + hard_right,
              "q": max(0, seq_len - soft_right)}
        if hard_right:
            ev["h"] = 1
        events.append(ev)
    if events:
        anchor = _clip_anchor(read)
        for ev in events:
            ev['anchor'] = anchor
    return events


def _cigar_pieces(cigartuples, ref_start: int):
    """Original CIGAR operations and their source reference/query anchors."""
    pieces = []
    ref_pos = ref_start
    q_pos = 0
    for op, length in cigartuples:
        pieces.append((op, ref_pos, length, q_pos))
        if op in (0, 7, 8):
            ref_pos += length
            q_pos += length
        elif op == 2:
            ref_pos += length
        elif op == 1:
            q_pos += length
        elif op == 4:
            q_pos += length
        elif op == 3:
            ref_pos += length
    return pieces


def _indel_events(pieces) -> list[dict]:
    """Deletion/insertion pieces joined across short aligned stretches (see
    SV_MERGE_GAP); an N skip is never part of an event."""
    from services.sv_alleles import cigar_replacements
    return cigar_replacements(pieces, piece_min=SV_PIECE_MIN, merge_gap=SV_MERGE_GAP)


def raw_indel_events(read, cigar=None) -> list[dict]:
    """``_indel_events(_cigar_pieces(...))`` for a whole read, before any
    ``min_len`` filter or reference normalisation (identical events).

    A 40 kb long read has hundreds of CIGAR operations but few indel pieces of
    at least SV_PIECE_MIN; only the groups around those (indels joined by
    aligned bridges of at most SV_MERGE_GAP bp in total) are walked, through
    the same ``cigar_replacements``."""
    import numpy as np
    if not _could_reach(getattr(read, "cigarstring", None), SV_PIECE_MIN):
        return []
    cig = _cigar_array(read) if cigar is None else cigar
    if cig is None or not len(cig):
        return []
    ops, lengths = cig[:, 0], cig[:, 1]
    big = np.flatnonzero(((ops == 1) | (ops == 2)) & (lengths >= SV_PIECE_MIN)).tolist()
    if not big:
        return []
    op_list, len_list = ops.tolist(), lengths.tolist()
    n = len(op_list)
    gap = SV_MERGE_GAP

    def linked(i, step):
        """The indel joined to indel ``i`` in direction ``step``, or None."""
        j, bridge = i + step, 0
        while 0 <= j < n:
            op = op_list[j]
            if op == 1 or op == 2:
                return j
            if op not in (0, 7, 8):
                return None
            bridge += len_list[j]
            if bridge > gap:
                return None
            j += step
        return None

    ref_advance = np.where((ops <= 0) | (ops == 7) | (ops == 8) | (ops == 2) | (ops == 3), lengths, 0)
    query_advance = np.where((ops <= 1) | (ops == 4) | (ops == 7) | (ops == 8), lengths, 0)
    ref_before = np.cumsum(ref_advance) - ref_advance
    query_before = np.cumsum(query_advance) - query_advance
    from services.sv_alleles import cigar_replacements
    events = []
    done = -1
    for b in big:
        if b <= done:
            continue
        first = b
        while (j := linked(first, -1)) is not None:
            first = j
        last = b
        while (j := linked(last, 1)) is not None:
            last = j
        done = last
        ref_pos = int(read.reference_start) + int(ref_before[first])
        q_pos = int(query_before[first])
        pieces = []
        for k in range(first, last + 1):
            op, length = op_list[k], len_list[k]
            pieces.append((op, ref_pos, length, q_pos))
            if op in (0, 7, 8):
                ref_pos += length
                q_pos += length
            elif op == 2:
                ref_pos += length
            elif op == 1:
                q_pos += length
        events.extend(cigar_replacements(pieces, piece_min=SV_PIECE_MIN, merge_gap=gap))
    return events


_PIECE_RE = re.compile(r"(?<!\d)(\d{2,})([ID])")


def _could_reach(cigarstring: Optional[str], min_len: int) -> bool:
    """Conservative C-level shortcut: never underestimate a merged span."""
    if not cigarstring:
        return False
    if has_large_indel(cigarstring, min_len):
        return True
    # Even two short pieces may reach the floor through their aligned bridge.
    # Walk any eligible piece rather than underestimate a merged event's span.
    return _PIECE_RE.search(cigarstring) is not None


def _large_pieces(read, min_len: int, mapper=None):
    """Eligible pieces, without an underestimate based on summed indel bases."""
    # Mapper.large_indels omits matched bridges and short opposite indels.
    # Exact replacements require the original CIGAR walk, even with a mapper.
    if not _could_reach(getattr(read, "cigarstring", None), min_len):
        return None
    return _cigar_pieces(read.cigartuples or (), int(read.reference_start))


def extract_sv_events(read, min_len: int = SV_MIN_LEN_DEFAULT, *, include_seq: bool = False,
                      mapper=None, reference=None, raw_indels=None) -> Optional[list[dict]]:
    """A pysam read's SV events (see the module docstring), or None.

    ``mapper``: the read's CigarCoordMapper when the caller built one (its
    CIGAR walk already gathered the long indel ops). ``raw_indels``: the
    read's ``raw_indel_events`` when the caller already has them (not
    modified)."""
    if getattr(read, "is_unmapped", False) or not isinstance(getattr(read, "reference_start", None), int):
        return None
    min_len = int(min_len)
    events: list[dict] = _clip_events(read, min_len)
    if raw_indels is not None:
        pieces = raw_indels
    else:
        pieces = _large_pieces(read, min_len, mapper)
        pieces = _indel_events(pieces) if pieces else None
    if pieces:
        indels = [dict(ev) for ev in pieces if ev["len"] >= min_len]
        if indels and reference is not None:
            from services.sv_alleles import normalize_allele, reference_session
            reference = reference_session(reference)
            indels = [normalized for ev in indels
                      if (normalized := normalize_allele(ev, read, reference)) is not None
                      and normalized['len'] >= min_len]
        if indels and include_seq:
            seq = read.query_sequence or ""
            for ev in indels:
                if ev["t"] == "I" and seq:
                    raw = ev.get('raw_pieces') or [ev]
                    inserted = ''.join(seq[p['q']:p['q'] + p['len']] for p in raw if p['t'] == 'I')
                    ev['seq'] = inserted[:SV_SEQ_PREVIEW]
                if ev.get('raw_pieces'):
                    ev['alt_seq'] = ev.get('alt_seq', seq[ev['q']:ev['q_end']])
        events.extend(indels)
    if len(events) > 1:
        events.sort(key=lambda ev: (ev["ref"], ev["t"]))
    if hasattr(read, "has_tag") and read.has_tag("SA"):
        try:
            events.extend(parse_sa_tag(str(read.get_tag("SA")), supplementary=bool(read.is_supplementary),
                                       read_reverse=bool(getattr(read, "is_reverse", False))))
        except Exception:
            pass
    return events or None


def deletion_spans(events: Optional[Iterable[dict]]) -> list[tuple[int, int]]:
    """Absolute ``[start, end)`` of a read's deletion events, sorted."""
    return sorted((int(p['ref']), int(p['ref']) + int(p['len'])) for ev in events or ()
                  for p in ev.get('raw_pieces') or [ev] if p.get('t') == 'D')


def event_span(ev: dict) -> tuple[int, int]:
    """The reference span an event occupies (an insertion or clip is one point)."""
    ref = int(ev["ref"])
    end = int(ev.get('ref_end', ref + int(ev['len']))) if ev.get('t') == 'D' or ev.get('ref_len', 0) else ref + 1
    # A canonical repeat anchor can lie outside the view containing its raw CIGAR.
    raw = int(ev.get('raw_ref', ref))
    return min(ref, raw), max(end, int(ev.get('raw_ref_end', raw)) + (0 if ev.get('ref_len', 0) else 1))


def sv_events_in_view(events: Optional[Sequence[dict]], start: int, end: int, min_len: int) -> Optional[list[dict]]:
    """A read's events of at least ``min_len`` overlapping ``[start, end)``; SA
    entries are kept whenever anything else is (they describe the read)."""
    if not events:
        return None
    kept = []
    sa = []
    for ev in events:
        t = ev.get("t")
        if t == "SA":
            sa.append(ev)
            continue
        if int(ev.get("len", 0)) < min_len:
            continue
        a, b = event_span(ev)
        if b > start and a < end:
            kept.append(ev)
    if not kept:
        return None
    return kept + sa


# ---------------------------------------------------------------------------
# Calls split at deletions


def read_deletion_cuts(read, min_len: int = SV_MIN_LEN_DEFAULT, mapper=None, raw_indels=None) -> list[tuple[int, int]]:
    """A pysam read's absolute deleted spans of at least ``min_len`` (cheap
    when it has none). ``raw_indels``: its ``raw_indel_events``, if known."""
    try:
        if raw_indels is not None:
            return deletion_spans(e for e in raw_indels if e['len'] >= min_len)
        pieces = _large_pieces(read, min_len, mapper)
        if not pieces:
            return []
        return deletion_spans(e for e in _indel_events(pieces) if e['len'] >= min_len)
    except Exception:
        return []


def split_span(start: int, end: int, cuts: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """``[start, end)`` minus the cuts (itself when none crosses it)."""
    if not cuts:
        return [(start, end)]
    return _subtract_spans(int(start), int(end), sorted(cuts))


_LAYER_ALIGNED_LIST_KEYS = ("annotation_names", "circular_ids", "_fiberbrowser_calls")


def _subtract_spans(a: int, b: int, cuts: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    pieces = []
    cur = a
    for cs, ce in cuts:
        if ce <= cur:
            continue
        if cs >= b:
            break
        if cs > cur:
            pieces.append((cur, min(cs, b)))
        cur = max(cur, ce)
        if cur >= b:
            break
    if cur < b:
        pieces.append((cur, b))
    return pieces


def _split_intervals(intervals, cuts):
    """(new intervals, index map new->old) or None when nothing crosses a cut."""
    if not intervals:
        return None
    lo = cuts[0][0]
    hi = max(b for _a, b in cuts)
    changed = False
    out = []
    index = []
    for idx, iv in enumerate(intervals):
        a, b = iv[0], iv[1]
        if b <= lo or a >= hi:
            out.append(iv)
            index.append(idx)
            continue
        crosses = False
        for cs, ce in cuts:
            if cs < b and ce > a:
                crosses = True
                break
        if not crosses:
            out.append(iv)
            index.append(idx)
            continue
        changed = True
        rest = list(iv[2:])
        for pa, pb in _subtract_spans(a, b, cuts):
            out.append([pa, pb, *rest])
            index.append(idx)
    return (out, index) if changed else None


def split_compact_read_at_deletions(read_data: dict, cuts: Sequence[tuple[int, int]]) -> dict:
    """Split a compact read's calls at deletions, in its own (region-relative)
    coordinates. Each piece keeps its call's size and qualities; nothing is
    left inside a deleted span. Mutates and returns ``read_data``."""
    if not cuts:
        return read_data
    cuts = sorted((int(a), int(b)) for a, b in cuts if b > a)
    if not cuts:
        return read_data
    # Live lift's per-call metadata (services/lift), parallel to intervals and fire.
    calls = read_data.get("_fiberbrowser_calls") or {}
    split = _split_intervals(read_data.get("intervals"), cuts)
    if split is not None:
        intervals, index = split
        if calls.get("intervals") is not None:
            calls["intervals"] = [calls["intervals"][i] if i < len(calls["intervals"]) else None for i in index]
        quals = read_data.get("qualities")
        if quals:
            # Primary qualities follow the positive (footprint) intervals.
            old = read_data["intervals"]
            pos_rank = {}
            rank = 0
            for i, iv in enumerate(old):
                if len(iv) > 2 and iv[2] > 0:
                    pos_rank[i] = rank
                    rank += 1
            new_q = []
            for new_iv, old_idx in zip(intervals, index):
                if len(new_iv) > 2 and new_iv[2] > 0 and old_idx in pos_rank and pos_rank[old_idx] < len(quals):
                    new_q.append(quals[pos_rank[old_idx]])
            read_data["qualities"] = new_q
        read_data["intervals"] = intervals
        if read_data.get("source_intervals"):
            # The primary calls' whole spans (keep_source_spans), split as a layer's are.
            primary = {"source_intervals": read_data["source_intervals"]}
            _split_source_intervals(primary, intervals, index, cuts)
            read_data["source_intervals"] = primary["source_intervals"]
    elif read_data.get("source_intervals"):
        primary = {"source_intervals": read_data["source_intervals"]}
        old = read_data.get("intervals") or []
        _split_source_intervals(primary, old, range(len(old)), cuts)
        read_data["source_intervals"] = primary["source_intervals"]
    fire = read_data.get("fire")
    if fire:
        split = _split_intervals(fire, cuts)
        if split is not None:
            read_data["fire"] = split[0]
            if calls.get("fire") is not None:
                calls["fire"] = [calls["fire"][i] if i < len(calls["fire"]) else None for i in split[1]]
    for layer in (read_data.get("layers") or {}).values():
        if not isinstance(layer, dict):
            continue
        split = _split_intervals(layer.get("intervals"), cuts)
        if split is None:
            # The visible calls cross no deletion, but their unclipped source
            # bounds (beyond the region) still may.
            _split_source_intervals(layer, layer.get("intervals") or [], range(len(layer.get("intervals") or [])), cuts)
            continue
        intervals, index = split
        layer["intervals"] = intervals
        qualities = layer.get("qualities")
        if qualities:
            layer["qualities"] = [
                [track[i] if i < len(track) else 0 for i in index] for track in qualities
            ]
        for key in _LAYER_ALIGNED_LIST_KEYS:
            values = layer.get(key)
            if values:
                layer[key] = [values[i] if i < len(values) else "" for i in index]
        _split_source_intervals(layer, intervals, index, cuts)
    return read_data


def _split_source_intervals(layer: dict, intervals, index, cuts) -> None:
    """Each call's unclipped source bounds cut to the piece of it its visible
    interval lies in (a source crossing a deletion no longer bridges it)."""
    sources = layer.get("source_intervals")
    if not sources:
        return
    lo = cuts[0][0]
    hi = max(b for _a, b in cuts)
    new_sources = []
    for iv, i in zip(intervals, index):
        src = sources[i] if i < len(sources) else iv
        if src[1] <= lo or src[0] >= hi:
            new_sources.append(src)
            continue
        pieces = _subtract_spans(int(src[0]), int(src[1]), cuts)
        match = next((p for p in pieces if p[0] <= iv[0] and p[1] >= iv[1]), None)
        if match is None:
            match = next((p for p in pieces if p[0] < iv[1] and p[1] > iv[0]), (iv[0], iv[1]))
        new_sources.append([match[0], match[1], *list(src[2:])])
    layer["source_intervals"] = new_sources


# ---------------------------------------------------------------------------
# Clusters across reads


def breakpoint_tolerance(length: int) -> float:
    return max(SV_BREAKPOINT_TOL_BP, SV_BREAKPOINT_TOL_FRAC * max(0, int(length)))


def events_match(t: str, ref: int, length: int, c_ref: float, c_len: float) -> bool:
    """One event against a cluster's (median) breakpoint and length."""
    tol = breakpoint_tolerance(max(length, c_len))
    if abs(ref - c_ref) > tol:
        return False
    if t == "D" and abs((ref + length) - (c_ref + c_len)) > tol:
        return False
    big = max(length, c_len)
    return big <= 0 or abs(length - c_len) <= SV_LENGTH_TOL_FRAC * big


def _median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2


def _sorted_median(s):
    n = len(s)
    if n == 0:
        return 0
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2


def _read_sv_events(read: dict):
    """Canonical SV event list for a read (consistent across discovery, indexing, and classification)."""
    return read.get("sv_evidence") or read.get("sv") or ()


def cluster_sv_events(reads: Iterable[dict], start: int, end: int, min_len: int, *,
                      reconcile_members: bool = True) -> tuple[list[dict], list[dict]]:
    """Cluster the reads' D/I events in ``[start, end)`` and pile up their clips.

    Returns (clusters, clip piles). A cluster is ``{t, ref, len, end, members:
    set(read ids)}``; a pile ``{side, ref, n}``."""
    # Materialize single-use iterators before the molecule-map pass (Round 42 L2).
    reads = list(reads)
    items = []
    event_metadata = {}
    seen_items = set()
    evidence_items = set()
    clips = []
    mol_key_map = _sv_molecule_key_map(reads)
    for read in reads:
        if read.get("live_lift"):
            continue  # map display observations are not native read evidence
        events = _read_sv_events(read)
        if not events:
            continue
        rid = _sv_molecule_key(read, mol_key_map)
        for ev in events:
            t = ev.get("t")
            if t not in ("D", "I", "S"):
                continue
            a, b = event_span(ev)
            if not (b > start and a < end):
                continue
            if reconcile_members and t in ("D", "I"):
                evidence_items.add((t, int(ev["ref"]), int(ev["len"]), rid))
            if int(ev.get("len", 0)) < min_len:
                continue
            if t == "S":
                clips.append((ev["side"], int(ev["ref"]), rid))
            else:
                item = (t, int(ev["ref"]), int(ev["len"]), rid)
                previous = event_metadata.get(item)
                if previous is None or json.dumps(ev, sort_keys=True) < json.dumps(previous, sort_keys=True):
                    event_metadata[item] = ev
                if item not in seen_items:
                    seen_items.add(item)
                    items.append(item)
    clusters: list[dict] = []
    by_type: dict[str, list[dict]] = {"D": [], "I": []}
    tol_bp, tol_frac, len_frac = SV_BREAKPOINT_TOL_BP, SV_BREAKPOINT_TOL_FRAC, SV_LENGTH_TOL_FRAC
    for t, ref, length, rid in sorted(items, key=lambda x: (x[1], x[0], x[2], str(x[3]))):
        best = None
        # events_match, inlined (this loop runs once per event in view).
        for c in by_type[t]:
            c_ref = c["ref"]
            c_len = c["len"]
            big = length if length > c_len else c_len
            tol = tol_frac * big
            if tol < tol_bp:
                tol = tol_bp
            if abs(ref - c_ref) > tol:
                continue
            if t == "D" and abs((ref + length) - (c_ref + c_len)) > tol:
                continue
            if big > 0 and abs(length - c_len) > len_frac * big:
                continue
            # Nearest compatible target; ties use the target and its first seed.
            score = (abs(ref - c_ref), abs(length - c_len), c_ref, c_len, c["seed"])
            if best is None or score < best_score:
                best, best_score = c, score
        if best is None:
            best = {"t": t, "refs": [], "lens": [], "alleles": [], "members": set(), "ref": ref, "len": length,
                    "seed": (ref, length, str(rid))}
            clusters.append(best)
            by_type[t].append(best)
        # Kept sorted, so the running median is one insort, not a sort per join.
        if rid in best["members"]:
            continue  # one median vote per molecule, including shifted merged-file records
        bisect.insort(best["refs"], ref)
        bisect.insort(best["lens"], length)
        best['alleles'].append(event_metadata[(t, ref, length, rid)])
        best["members"].add(rid)
        best["ref"] = _sorted_median(best["refs"])
        best["len"] = _sorted_median(best["lens"])
    out = []
    evidence_index = {}
    for t in ("D", "I"):
        rows = sorted((r, n, str(rid), rid) for et, r, n, rid in evidence_items if et == t)
        evidence_index[t] = ([row[0] for row in rows], rows)
    targets = set()
    for c in sorted(clusters, key=lambda c: (-len(c["members"]), c["ref"], c["t"], c["len"], c["seed"])):
        ref = int(round(c["ref"]))
        length = int(round(c["len"]))
        target = (c["t"], ref, length)
        if target in targets:
            continue
        # A stranded singleton must not acquire a second shadow pile merely
        # because a stronger pile's median moved into its tolerance range.
        if len(c["members"]) == 1 and any(t == c["t"] and events_match(t, ref, length, r, n)
                                          for t, r, n in targets):
            continue
        targets.add(target)
        refs, rows = evidence_index[c["t"]]
        tol = breakpoint_tolerance(length / (1 - SV_LENGTH_TOL_FRAC))
        nearby = rows[bisect.bisect_left(refs, ref - tol):bisect.bisect_right(refs, ref + tol)]
        out.append({
            "t": c["t"], "ref": ref, "len": length,
            "end": ref + length if c["t"] == "D" else ref,
            # Reconcile against the rounded final target, including events originally
            # put in adjacent clusters. Never retain stale running-median members.
            "members": {rid for r, n, _key, rid in nearby if events_match(c["t"], r, n, ref, length)}
                       if reconcile_members else c["members"],
        })
        alleles = c['alleles']
        if any('ref_len' in ev for ev in alleles):
            ref_len = int(round(_median([ev.get('ref_len', ev['len'] if ev['t'] == 'D' else 0) for ev in alleles])))
            alt_len = int(round(_median([ev.get('alt_len', ev['len'] if ev['t'] == 'I' else 0) for ev in alleles])))
            out[-1].update(ref_len=ref_len, alt_len=alt_len, end=ref + ref_len,
                           raw_ref=int(round(_median([ev.get('raw_ref', ev['ref']) for ev in alleles]))),
                           uncertainty=[min(ev.get('uncertainty', [ev['ref'], ev['ref']])[0] for ev in alleles),
                                        max(ev.get('uncertainty', [ev['ref'], ev['ref']])[1] for ev in alleles)])
    piles: list[dict] = []
    for side, ref, rid in sorted(clips, key=lambda x: (x[0], x[1])):
        pile = piles[-1] if piles and piles[-1]["side"] == side and ref - piles[-1]["_last"] <= SV_CLIP_TOL_BP else None
        if pile is None:
            pile = {"side": side, "refs": [], "ids": set(), "_last": ref}
            piles.append(pile)
        pile["refs"].append(ref)
        pile["ids"].add(rid)
        pile["_last"] = ref
    clip_out = [{"side": p["side"], "ref": int(round(_median(p["refs"]))), "n": len(p["ids"])} for p in piles]
    out.sort(key=lambda c: (c["ref"], c["t"], c["len"]))
    return out, clip_out


def insertion_clip_tolerance(length: int) -> float:
    """How far an insertion carrier's clip may lie from the insertion."""
    return max(SV_BREAKPOINT_TOL_BP, min(breakpoint_tolerance(length), SV_INS_CLIP_TOL_MAX))


def insertion_clip_min(length: int) -> int:
    """The historical insertion-carrier clip floor (50 bp), independent of
    the evidence extraction floor and the requested glyph/seed cutoff."""
    return SV_MIN_LEN_DEFAULT


def insertion_clip_at(events: Iterable[dict], ref: int, length: int, uncertainty=None) -> Optional[dict]:
    """The read's clip (``S`` event) at insertion ``ref``: either side (an
    ``R`` clip's ``ref`` is the alignment end, an ``L`` clip's the alignment
    start, so the clipped bases face the insertion), at least
    ``insertion_clip_min`` long, the nearest one."""
    tol = insertion_clip_tolerance(length)
    floor = insertion_clip_min(length)
    lo, hi = uncertainty or (ref, ref)
    best = None
    for ev in events or ():
        if ev.get("t") != "S" or int(ev.get("len", 0)) < floor:
            continue
        ev_ref = int(ev["ref"])
        d = max(lo - ev_ref, ev_ref - hi, 0)
        if d <= tol and (best is None or d < best[0]):
            best = (d, ev)
    return best[1] if best else None


def carrier_evidence(read: dict, t: str, ref: int, length: int, chrom: Optional[str] = None, *, uncertainty=None) -> Optional[dict]:
    """How a read carries the event, or None:

    - ``{'kind': 'cigar', 'event': ev}``: a matching D/I event (the nearest);
    - ``{'kind': 'sa'}`` (deletions): a clip at one breakpoint with a
      same-strand SA segment on the same chromosome reaching the other;
    - ``{'kind': 'clip', 'clip': ev}`` (insertions): a clip at the breakpoint
      (``insertion_clip_at``), with or without an SA segment.
    """
    if read.get("live_lift"):
        return None  # authoritative projection remains capability-gated
    events = _read_sv_events(read)
    best = None
    for ev in events:
        if ev.get("t") == t and allele_matches(ev, t, ref, length, uncertainty):
            d = abs(int(ev["ref"]) - ref)
            if best is None or d < best[0]:
                best = (d, ev)
    if best is not None:
        return {"kind": "cigar", "event": best[1], "level": "confirmed"}
    junction = junction_evidence(read, t, ref, length, chrom, uncertainty=uncertainty)
    if junction is not None:
        return junction
    if t == "I":
        clip = insertion_clip_at(events, ref, length, uncertainty)
        return {"kind": "clip", "clip": clip, "level": "putative"} if clip is not None else None
    if t != "D":
        return None
    lo, hi = uncertainty or (ref, ref)
    end = ref + length
    tol = breakpoint_tolerance(length)
    clips = [ev for ev in events if ev.get("t") == "S"]
    if not clips:
        return None
    segments = [ev for ev in events if ev.get("t") == "SA"]
    for clip in clips:
        cref = int(clip["ref"])
        side = clip["side"]
        is_right_hit = side == "R" and abs(cref - ref) <= tol
        is_left_hit = side == "L" and abs(cref - end) <= tol
        if not (is_right_hit or is_left_hit):
            continue
        for seg in segments:
            if chrom is not None and seg.get("chrom") != chrom:
                continue
            if seg.get("same_strand") is False:
                continue  # an inversion's segment, not a deletion's
            seg_start = int(seg["pos"])
            seg_end = seg_start + int(seg.get("cigar_ref_len", 0))
            if is_right_hit and abs(seg_start - end) <= tol:
                return {"kind": "sa", "clip": clip, "level": "putative"}
            if is_left_hit and abs(seg_end - ref) <= tol:
                return {"kind": "sa", "clip": clip, "level": "putative"}
    for clip in clips:
        if ((clip['side'] == 'R' and lo - tol <= int(clip['ref']) <= hi + tol)
                or (clip['side'] == 'L' and lo + length - tol <= int(clip['ref']) <= hi + length + tol)):
            return {'kind': 'clip', 'clip': clip, 'level': 'putative'}
    return None


def junction_evidence(read: dict, t: str, ref: int, length: int, chrom=None, *, uncertainty=None) -> Optional[dict]:
    """Only high-quality, same-strand, non-overlapping query-collinear junctions confirm."""
    segments = read.get('sv_segments') or []
    if len(segments) < 2 or t not in ('D', 'I'):
        return None
    tol = breakpoint_tolerance(length)
    lo, hi = uncertainty or (ref, ref)
    lo_bound, hi_bound = lo - tol, hi + tol
    left_candidates = []
    for left in segments:
        if int(left.get('mapq', 0)) < SV_JUNCTION_MIN_MAPQ or 'q_end' not in left:
            continue
        left_chrom = left.get('chrom')
        if chrom is not None and left_chrom != chrom:
            continue
        if 'pos' not in left or 'cigar_ref_len' not in left:
            continue
        lend = int(left['pos']) + int(left['cigar_ref_len'])
        if lo_bound <= lend <= hi_bound:
            left_candidates.append((left, left_chrom, left.get('strand'), left.get('query_length'), lend, int(left['q_end'])))
    if not left_candidates:
        return None
    # Index eligible right segments by (chrom, strand, query_length) sorted by reference start
    # (and lazily by query start for dense overlapping-position buckets) while keeping original
    # segment indices so selection matches exact input-order precedence without quadratic scans.
    right_by_key: dict[tuple, list[tuple[int, int, int, dict]]] = {}
    for idx, right in enumerate(segments):
        if int(right.get('mapq', 0)) < SV_JUNCTION_MIN_MAPQ or 'q_start' not in right or 'pos' not in right:
            continue
        rchrom = right.get('chrom')
        if chrom is not None and rchrom != chrom:
            continue
        rkey = (rchrom, right.get('strand'), right.get('query_length'))
        right_by_key.setdefault(rkey, []).append((int(right['pos']), idx, int(right['q_start']), right))
    indexed_rights: dict[tuple, tuple[list[int], list[tuple[int, int, int, dict]]]] = {}
    indexed_by_q: dict[tuple, tuple[list[int], list[tuple[int, int, int, dict]]]] = {}
    for rkey, items in right_by_key.items():
        items.sort(key=lambda item: (item[0], item[1]))
        indexed_rights[rkey] = ([item[0] for item in items], items)

    _CLIP_UNSET = object()
    clip_cache = _CLIP_UNSET
    for left, left_chrom, left_strand, left_qlen, lend, qleft in left_candidates:
        rkey = (left_chrom, left_strand, left_qlen)
        bucket = indexed_rights.get(rkey)
        if bucket is None:
            continue
        rpositions, ritems = bucket
        target_rstart = lend + length if t == 'D' else lend
        start_idx = bisect.bisect_left(rpositions, math.floor(target_rstart - tol))
        end_idx = bisect.bisect_right(rpositions, math.ceil(target_rstart + tol))
        if end_idx <= start_idx:
            continue
        candidates_slice = ritems[start_idx:end_idx]
        if end_idx - start_idx > 16:
            q_bucket = indexed_by_q.get(rkey)
            if q_bucket is None:
                q_sorted = sorted(ritems, key=lambda item: (item[2], item[1]))
                q_bucket = ([item[2] for item in q_sorted], q_sorted)
                indexed_by_q[rkey] = q_bucket
            qvals, qitems = q_bucket
            if t == 'D':
                q_lo_val, q_hi_val = qleft, qleft + SV_CLIP_TOL_BP
            elif length <= 0:
                q_lo_val, q_hi_val = qleft, qleft
            else:
                q_lo_val = math.floor(qleft + length * (1.0 - SV_LENGTH_TOL_FRAC))
                q_hi_val = math.ceil(qleft + length / (1.0 - SV_LENGTH_TOL_FRAC))
            q_start_i = bisect.bisect_left(qvals, q_lo_val)
            q_end_i = bisect.bisect_right(qvals, q_hi_val)
            if q_end_i <= q_start_i:
                continue
            if (q_end_i - q_start_i) < (end_idx - start_idx):
                candidates_slice = qitems[q_start_i:q_end_i]

        best_orig_idx: Optional[int] = None
        best_result: Optional[dict] = None
        for rstart, orig_idx, qright, right in candidates_slice:
            if best_orig_idx is not None and orig_idx >= best_orig_idx:
                continue
            if left is right:
                continue
            gap = qright - qleft
            if gap < 0:
                continue
            if t == 'D' and abs(rstart - lend - length) <= tol and gap <= SV_CLIP_TOL_BP:
                best_orig_idx = orig_idx
                best_result = {'kind': 'sa', 'level': 'confirmed', 'junction': [left, right]}
            elif t == 'I' and abs(rstart - lend) <= tol and events_match('I', ref, gap, ref, length):
                # A hard-clipped interval has no sequence in this record.
                a, b = read.get('sequence_span', [0, 0])
                if a <= qleft and qright <= b:
                    if clip_cache is _CLIP_UNSET:
                        clip_cache = insertion_clip_at(
                            [ev for ev in read.get('sv_evidence') or read.get('sv') or [] if not ev.get('h')],
                            ref,
                            length,
                            uncertainty,
                        )
                    if clip_cache is not None:
                        best_orig_idx = orig_idx
                        best_result = {'kind': 'sa', 'level': 'confirmed', 'clip': clip_cache, 'junction': [left, right]}
        if best_result is not None:
            return best_result
    return None


def read_carries(read: dict, t: str, ref: int, length: int, chrom: Optional[str] = None) -> Optional[str]:
    """How the read carries the event: 'cigar', 'sa' (deletions), 'clip'
    (insertions) or None (see ``carrier_evidence``)."""
    evidence = carrier_evidence(read, t, ref, length, chrom)
    return evidence["kind"] if evidence and evidence["level"] == "confirmed" else None


def allele_matches(event, t, ref, length, uncertainty=None):
    """Length-compatible CIGAR evidence at tolerance/equivalent placements."""
    if events_match(t, int(event['ref']), int(event['len']), ref, length):
        return True
    lo, hi = uncertainty or (ref, ref)
    elo, ehi = event.get('uncertainty', (event['ref'], event['ref']))
    return (max(lo, elo) <= min(hi, ehi)
            and events_match(t, ref, int(event['len']), ref, length))


def clip_matches(clip, target):
    if target['t'] == 'I':
        return insertion_clip_at([clip], target['ref'], target['len'], target.get('uncertainty')) is not None
    lo, hi = target.get('uncertainty', (target['ref'], target['ref']))
    point = int(clip['ref']) - (target['len'] if clip['side'] == 'L' else 0)
    return lo - breakpoint_tolerance(target['len']) <= point <= hi + breakpoint_tolerance(target['len'])


def other_insertion_at(read: dict, ref: int, length: int, uncertainty=None) -> bool:
    lo, hi = uncertainty or (ref, ref)
    tol = breakpoint_tolerance(length)
    return any(ev.get('t') == 'I' and ev.get('len', 0) > SV_EVIDENCE_FLOOR
               and max(lo, ev.get('uncertainty', [ev['ref'], ev['ref']])[0])
                   <= min(hi, ev.get('uncertainty', [ev['ref'], ev['ref']])[1]) + tol
               for ev in read.get('sv_evidence') or read.get('sv') or ())


# A summary's reads' large deletion spans, computed once per read (sv_summary_for_reads): {id(read): (read, spans)}.
_deletion_memo = contextvars.ContextVar('sv_deletion_memo', default=None)


def _large_deletions(read: dict) -> list:
    return [(start, end) for start, end in deletion_spans(read.get('sv_evidence') or read.get('sv') or [])
            if end - start > SV_EVIDENCE_FLOOR]


def read_spans(read: dict, a: int, b: int) -> Optional[bool]:
    """Whether a read's alignment covers ``[a, b)`` (None: no alignment bounds)."""
    rs, re_ = read.get("reference_start"), read.get("reference_end")
    if not isinstance(rs, int) or not isinstance(re_, int):
        return None
    if 'aligned_blocks' in read:
        return any(int(s) <= a and int(e) >= b for s, e in read['aligned_blocks'])
    # Legacy compact records still expose large deletion gaps as events.
    memo = _deletion_memo.get()
    entry = memo.get(id(read)) if memo is not None else None
    if entry is not None and entry[0] is read:
        large = entry[1]
    else:
        large = _large_deletions(read)
    if any(start < b and end > a for start, end in large):
        return False
    spans = read.get("alignment_spans")
    if spans:
        return any(int(s) <= a and int(e) >= b for s, e in spans)
    return rs <= a and re_ >= b


def classify_allele_evidence(read: dict, t: str, ref: int, length: int, margin: int = SV_SPAN_MARGIN,
                             chrom: Optional[str] = None, *, targets=(), include_putative=False, include_ambiguous=False, include_conflicting=False, conflict_options=None,
                             target_end=None, uncertainty=None, _clip_targets_memo=None) -> tuple[int, Optional[dict]]:
    """(allele, evidence): 0 carrier (with ``carrier_evidence``), 1 reference
    (spans both breakpoints +- margin without it), 2 not informative. A read
    with another insertion at an insertion's site is not informative
    (evidence ``{'kind': 'other'}``)."""
    if read.get("live_lift"):
        return 2, None
    evidence = carrier_evidence(read, t, ref, length, chrom, uncertainty=uncertainty)
    if evidence is not None:
        if evidence['level'] == 'putative':
            lo, hi = uncertainty or (ref, ref)
            end = target_end if target_end is not None else ref + (length if t == 'D' else 0)
            reason = clip_conflict(read, evidence['clip'], lo, end + hi - ref, chrom, conflict_options)
            if reason:
                evidence = {**evidence, 'level': 'conflicting', 'reason': reason}
        if evidence['level'] == 'putative':
            clip = evidence['clip']
            if _clip_targets_memo is not None:
                ckey = (clip.get('t'), int(clip['ref']), int(clip.get('len', 0)), clip.get('side'))
                matched = _clip_targets_memo.get(ckey)
                if matched is None:
                    matched = tuple(
                        (target['t'], target['ref'], target['len'])
                        for target in targets
                        if clip_matches(clip, target)
                    )
                    _clip_targets_memo[ckey] = matched
                compatible = {(t, ref, length), *matched}
            else:
                compatible = {(t, ref, length)}
                for target in targets:
                    if clip_matches(clip, target):
                        compatible.add((target['t'], target['ref'], target['len']))
            if len(compatible) > 1:
                evidence = {**evidence, 'level': 'ambiguous', 'targets': sorted(compatible)}
        return (0 if evidence['level'] == 'confirmed' or (include_putative and evidence['level'] == 'putative')
                     or (include_ambiguous and evidence['level'] == 'ambiguous')
                     or (include_conflicting and evidence['level'] == 'conflicting') else 2), evidence
    if t == "I" and other_insertion_at(read, ref, length, uncertainty):
        return 2, {"kind": "other"}
    end = target_end if target_end is not None else ref + length if t == "D" else ref
    lo, hi = uncertainty or (ref, ref)
    if read_spans(read, lo - margin, end + hi - ref + margin):
        return 1, None
    return 2, None


def classify_allele(read: dict, t: str, ref: int, length: int, margin: int = SV_SPAN_MARGIN,
                    chrom: Optional[str] = None) -> int:
    """0 carrier, 1 reference (spans both breakpoints +- margin without it), 2 not informative."""
    return classify_allele_evidence(read, t, ref, length, margin, chrom)[0]


def _sv_declared_library(read) -> Optional[str]:
    """Return the explicit declared source library label if present, never a raw BAM file path
    on an undeclared merged dataset (Round 43 H4)."""
    dlib = read.get('declared_library_id')
    if dlib is not None:
        return str(dlib)
    aid = read.get('analysis_id')
    lib = read.get('library_id')
    if lib is not None and isinstance(aid, str) and aid.startswith('alignment-record:v1:'):
        return str(lib)
    return None


def _sv_record_source(read) -> Optional[str]:
    """Source identity for a native or compact read record (declared_library_id, qualified library_id,
    _path, or _key[0])."""
    dlib = _sv_declared_library(read)
    if dlib is not None:
        return dlib
    src = read.get('_path')
    if src is not None:
        return str(src)
    key = read.get('_key')
    if isinstance(key, (tuple, list)) and key and key[0] is not None:
        return str(key[0])
    return None


def _sv_molecule_key_map(reads) -> dict[tuple, str]:
    """Map every declared physical molecule ``(source, QNAME)`` to one deterministic canonical
    ``analysis_id`` so multiple primaries and supplementary-only windows of the SAME physical
    molecule vote and reconcile together (Round 42 H3 / Round 43 H4)."""
    reads_list = reads if isinstance(reads, list) else list(reads)
    primary: dict[tuple, str] = {}
    for read in reads_list:
        aid = read.get('analysis_id')
        if aid and not read.get('supplementary') and not read.get('live_lift'):
            src = _sv_record_source(read)
            if src is not None:
                key = (src, read.get('id'))
                cur = primary.get(key)
                aid_s = str(aid)
                if cur is None or aid_s < cur:
                    primary[key] = aid_s
    # Also reconcile supplementary-only windows where no primary lies in view.
    has_primary = set(primary.keys())
    for read in reads_list:
        aid = read.get('analysis_id')
        if aid and read.get('supplementary') and not read.get('live_lift'):
            src = _sv_record_source(read)
            if src is not None:
                key = (src, read.get('id'))
                if key in has_primary:
                    continue
                cur = primary.get(key)
                aid_s = str(aid)
                if cur is None or aid_s < cur:
                    primary[key] = aid_s
    return primary


def _sv_molecule_key(read, primary_map: dict[tuple, str]):
    if read.get('live_lift'):
        return read.get('id')
    src = _sv_record_source(read)
    if src is not None:
        mapped = primary_map.get((src, read.get('id')))
        if mapped is not None:
            return mapped
    aid = read.get('analysis_id')
    return str(aid) if aid else read.get('id')


def classify_molecules(entries, *, t: str, ref: int, length: int, margin: int = SV_SPAN_MARGIN,
                       chrom: Optional[str] = None, targets=None, include_putative=True, include_ambiguous=False, include_conflicting=False, conflict_options=None, target_end=None, uncertainty=None, _prepared_bundles=None, _clip_targets_memo=None) -> dict:
    """Classify (compact read, original item) entries, once per molecule identity (QNAME for
    single-library datasets, declared-library alignment-record:v1 for multi-library datasets; Round 39 H10)."""
    entries_list = list(entries)
    primary_aid_by_file_qname = _sv_molecule_key_map(read for read, _ in entries_list)
    grouped = {}
    for read, item in entries_list:
        rid = _sv_molecule_key(read, primary_aid_by_file_qname)
        if _prepared_bundles is not None and rid in _prepared_bundles:
            if rid not in grouped:
                grouped[rid] = _prepared_bundles[rid]
            continue
        for alignment in ([read] if read.get('live_lift') else read.get('sv_alignments') or [read]):
            grouped.setdefault(rid, []).append((alignment, item))
    if targets is None:
        rows = [read for bundle in grouped.values() for read, _ in bundle]
        targets, _ = cluster_sv_events(rows, 0, 2**63, min(SV_MIN_LEN_DEFAULT, length), reconcile_members=False)
    if target_end is None:
        spans = [ev.get('ref_len', ev['len'] if t == 'D' else 0)
                 for bundle in grouped.values() for read, _ in bundle
                 for ev in read.get('sv_evidence') or read.get('sv') or []
                 if ev.get('t') == t and events_match(t, ev['ref'], ev['len'], ref, length)]
        target_end = ref + int(round(_median(spans))) if spans else ref + (length if t == 'D' else 0)
    if uncertainty is None:
        bounds = [target.get('uncertainty', (target['ref'], target['ref'])) for target in targets
                  if target['t'] == t and events_match(t, target['ref'], target['len'], ref, length)]
        uncertainty = (min([ref] + [b[0] for b in bounds]), max([ref] + [b[1] for b in bounds]))
    from services.sv_molecules import unique_segments
    by_name = {}
    for name, bundle in grouped.items():
        if _prepared_bundles is not None and name in _prepared_bundles:
            prepared = bundle
        elif len(bundle) > 1:
            segments = unique_segments([read for read, _ in bundle])
            prepared = [({**read, 'sv_segments': segments}, item) for read, item in bundle]
        else:
            prepared = bundle
        calls = []
        for read, item in prepared:
            allele, evidence = classify_allele_evidence(read, t, ref, length, margin,
                chrom=read.get('file_chrom', chrom), targets=targets, include_putative=include_putative, include_ambiguous=include_ambiguous, include_conflicting=include_conflicting, conflict_options=conflict_options, target_end=target_end, uncertainty=uncertainty, _clip_targets_memo=_clip_targets_memo)
            calls.append({'allele': allele, 'evidence': evidence, 'record': item, 'read': read})
        if len(calls) == 1:
            winner = calls[0]
        else:
            # When two non-supplementary primary records of the same declared physical molecule
            # directly disagree (one carrier, one reference), reconcile as conflicting rather than
            # letting one primary silently override the other (Round 42 H3). Legacy single-library /
            # undeclared merged-file cohorts retain their documented split precedence below.
            primary_calls = [c for c in calls if not c['read'].get('supplementary')]
            primary_alleles = {c['allele'] for c in primary_calls}
            has_declared_library = any(_sv_declared_library(c['read']) is not None for c in primary_calls)
            if has_declared_library and len(primary_calls) >= 2 and 0 in primary_alleles and 1 in primary_alleles:
                winner = {
                    'allele': 2,
                    'evidence': {'kind': 'conflict', 'level': 'conflicting', 'reason': 'conflicting_molecule_alignments'},
                    'record': primary_calls[0]['record'],
                    'read': primary_calls[0]['read'],
                }
            else:
                def primary_rank(call):
                    ev = call['evidence'] or {}
                    level = ev.get('level')
                    return ({'confirmed': 0, 'putative': 1, 'conflicting': 2, 'ambiguous': 3}.get(level, 4 if call['allele'] == 1 else 5),
                            {'cigar': 0, 'sa': 1, 'clip': 2}.get(ev.get('kind'), 3),
                            bool(call['read'].get('supplementary')))
                ranked = [(primary_rank(c), c) for c in calls]
                best_primary = min(r for r, _c in ranked)
                tied = [c for r, c in ranked if r == best_primary]
                if len(tied) == 1:
                    winner = tied[0]
                else:
                    winner = min(
                        tied,
                        key=lambda call: repr(sorted((call['read'].get('sv_evidence') or call['read'].get('sv') or []), key=repr)),
                    )
        by_name[name] = {**winner, 'evidence_bundle': calls}
    return by_name


_SV_COHORT_CACHE_BYTES = 64 * 1024 * 1024
_sv_cohort_cache = None


def _get_sv_cohort_cache():
    global _sv_cohort_cache
    if _sv_cohort_cache is None:
        from services.byte_cache import ByteCache
        _sv_cohort_cache = ByteCache(_SV_COHORT_CACHE_BYTES)
    return _sv_cohort_cache


class _SvCohortIndexEntry:
    __slots__ = ("data", "retained_bytes")

    def __init__(self, data: dict, retained_bytes: int):
        self.data = data
        self.retained_bytes = int(retained_bytes)


def _special_outer_bounds(read: dict, rs: int, re_: int) -> tuple[int, int]:
    """Conservative outer reference span covering any single block/span of ``read``."""
    if "aligned_blocks" in read:
        ab = read["aligned_blocks"]
        if not ab:
            return 1, 0
        lo = min(int(s) for s, _e in ab)
        hi = max(int(e) for _s, e in ab)
        return lo, hi
    spans = read.get("alignment_spans")
    if spans:
        lo = min(int(s) for s, _e in spans)
        hi = max(int(e) for _s, e in spans)
        return lo, hi
    return rs, re_


def sv_summary_for_reads(reads: Sequence[dict], start: int, end: int, min_len: int, *,
                         margin: int = SV_SPAN_MARGIN, scope: str = "all", chrom: Optional[str] = None, conflict_options=None,
                         fast: bool = True, _cohort_cache_host=None) -> Optional[dict]:
    """Classify final targets with the split/lens rule, counting QNAMEs. ``fast=False`` classifies every candidate
    one by one (the reference the fast count is tested against).

    The index only selects possible carriers/reference records; classification
    and molecule reduction are shared. No original cluster membership is trusted.
    """
    import weakref
    import numpy as np
    from services.server_activity import track_phase_or_activity

    n_reads = len(reads)
    with track_phase_or_activity(
        "sv_summary", "Analysing structural variants…", phase="computing SV summary",
        done=0, total=n_reads, unit="reads",
    ) as _sv_act:
        cached_idx = None
        cache_key = None
        cohort_cache = None
        if fast and _cohort_cache_host is not None:
            cache_key = (id(_cohort_cache_host), id(reads), n_reads, chrom)
            cohort_cache = _get_sv_cohort_cache()
            entry = cohort_cache.get(cache_key)
            if entry is not None:
                cached_idx = entry.data

        cluster_source = cached_idx["sv_reads"] if cached_idx is not None else reads
        clusters, clips = cluster_sv_events(cluster_source, start, end, min_len, reconcile_members=False)
        if not clusters and not clips:
            return None
        competition = clusters if min_len == SV_MIN_LEN_DEFAULT else cluster_sv_events(
            cluster_source, start, end, min(min_len, SV_MIN_LEN_DEFAULT), reconcile_members=False)[0]
        if cached_idx is not None:
            mol_keys = cached_idx["mol_keys"]
            molecule_indices = cached_idx["molecule_indices"]
            single = cached_idx["single"]
            starts = cached_idx["starts"]
            ends = cached_idx["ends"]
            plain = cached_idx["plain"]
            special_rows = cached_idx["special_rows"]
            special_starts = cached_idx["special_starts"]
            special_ends = cached_idx["special_ends"]
            event_items = cached_idx["event_items"]
            event_refs = cached_idx["event_refs"]
            range_starts = cached_idx["range_starts"]
            range_ends = cached_idx["range_ends"]
            range_rows = cached_idx["range_rows"]
            vec_starts = cached_idx["vec_starts"]
            vec_ends = cached_idx["vec_ends"]
            vec_pos_by_row = cached_idx["vec_pos_by_row"]
            deletion_memo_map = cached_idx["deletion_memo_map"]
        else:
            starts, ends, plain = [], [], []
            special_list, special_starts_list, special_ends_list = [], [], []
            event_items, event_ranges = [], []
            molecule_indices = {}
            try:
                from services.background_work import checkpoint as _checkpoint
            except ImportError:   # pragma: no cover - the SV module alone
                _checkpoint = None
            if _checkpoint is not None:
                _checkpoint()
            # First pass: group molecules so we know single-row molecules before indexing spans/segments.
            mol_key_map = _sv_molecule_key_map(reads)
            mol_keys = [_sv_molecule_key(read, mol_key_map) for read in reads]
            for i, read in enumerate(reads):
                if not i & 1023 and _checkpoint is not None:
                    _checkpoint()
                molecule_indices.setdefault(mol_keys[i], []).append(i)
            # One-row molecules (classified directly below).
            single = [len(molecule_indices[mol_keys[i]]) == 1 and not read.get('sv_alignments') for i, read in enumerate(reads)] if fast else None
            # Single-row non-lifted reads with <2 sv_segments and a single reference span (either a 1-block
            # aligned_blocks or a legacy record with no alignment_spans/large deletions) only need Python
            # classification for a cluster when an indexed SV event or range falls near that cluster;
            # everywhere else they are reference-informative iff their span covers [u0 - margin, cend + u1 - ref + margin].
            vec_rows, vec_starts_list, vec_ends_list = [], [], []
            sv_reads = [] if (fast and _cohort_cache_host is not None) else None
            deletion_memo_map = {} if fast else None
            for i, read in enumerate(reads):
                if not i & 511:
                    if _checkpoint is not None and not i & 1023:
                        _checkpoint()   # a follow-up whose client went (hide/show) stops here
                    _sv_act.set_progress(i, n_reads, unit="reads")
                has_aligned_blocks = "aligned_blocks" in read
                large_del = None
                if fast and not has_aligned_blocks:
                    large_del = _large_deletions(read)
                    deletion_memo_map[id(read)] = (read, large_del)
                rs, re_ = read.get("reference_start"), read.get("reference_end")
                if isinstance(rs, int) and isinstance(re_, int):
                    if fast:
                        segs = read.get("sv_segments") or ()
                        vec_eligible = single[i] and not read.get("live_lift") and len(segs) < 2
                        if has_aligned_blocks:
                            ab = read["aligned_blocks"]
                            if len(ab) == 1:
                                vs, ve = int(ab[0][0]), int(ab[0][1])
                                if vec_eligible:
                                    vec_rows.append(i)
                                    vec_starts_list.append(vs)
                                    vec_ends_list.append(ve)
                                else:
                                    special_list.append(i)
                                    special_starts_list.append(vs)
                                    special_ends_list.append(ve)
                            elif len(ab) > 1:
                                slo, shi = _special_outer_bounds(read, rs, re_)
                                special_list.append(i)
                                special_starts_list.append(slo)
                                special_ends_list.append(shi)
                            # Empty aligned_blocks never spans; only event_items/event_ranges can recruit it.
                        elif read.get("alignment_spans") or large_del:
                            slo, shi = _special_outer_bounds(read, rs, re_)
                            special_list.append(i)
                            special_starts_list.append(slo)
                            special_ends_list.append(shi)
                        elif vec_eligible:
                            vec_rows.append(i)
                            vec_starts_list.append(rs)
                            vec_ends_list.append(re_)
                        else:
                            plain.append(i)
                            starts.append(rs)
                            ends.append(re_)
                    else:
                        if read.get("alignment_spans"):
                            slo, shi = _special_outer_bounds(read, rs, re_)
                            special_list.append(i)
                            special_starts_list.append(slo)
                            special_ends_list.append(shi)
                        else:
                            plain.append(i)
                            starts.append(rs)
                            ends.append(re_)
                ev_list = _read_sv_events(read)
                if sv_reads is not None and ev_list and not read.get("live_lift"):
                    sv_reads.append(read)
                for ev in ev_list:
                    if ev.get("t") in ("I", "D", "S"):
                        ev_ref = int(ev["ref"])
                        event_items.append((ev_ref, i))
                        lo, hi = ev.get('uncertainty', (ev_ref, ev_ref))
                        if hi > lo or lo != ev_ref:
                            event_ranges.append((int(lo), int(hi), i))
                segs = read.get('sv_segments') or ()
                # junction_evidence requires >=2 segments (or a multi-row molecule whose alignments merge segments).
                if not fast or len(segs) >= 2 or not single[i]:
                    for segment in segs:
                        if chrom is None or segment.get('chrom') == chrom or segment.get('chrom') == read.get('file_chrom'):
                            event_items.extend(((int(segment['pos']), i),
                                                (int(segment['pos']) + int(segment['cigar_ref_len']), i)))
            _sv_act.set_progress(n_reads, n_reads, unit="reads")
            event_items.sort()
            event_refs = [r for r, _i in event_items]
            starts, ends, plain = np.asarray(starts, dtype=int), np.asarray(ends, dtype=int), np.asarray(plain, dtype=int)
            special_rows = np.asarray(special_list, dtype=int)
            special_starts = np.asarray(special_starts_list, dtype=int)
            special_ends = np.asarray(special_ends_list, dtype=int)
            range_starts, range_ends, range_rows = (np.asarray(values, dtype=int)
                for values in zip(*event_ranges)) if event_ranges else (np.array([], dtype=int),) * 3
            vec_starts = np.asarray(vec_starts_list, dtype=int) if vec_rows else None
            vec_ends = np.asarray(vec_ends_list, dtype=int) if vec_rows else None
            vec_pos_by_row = {row_idx: pos for pos, row_idx in enumerate(vec_rows)} if vec_rows else {}
            if fast and _cohort_cache_host is not None and cache_key is not None and cohort_cache is not None:
                built_idx = {
                    "sv_reads": sv_reads,
                    "mol_keys": mol_keys,
                    "molecule_indices": molecule_indices,
                    "single": single,
                    "starts": starts,
                    "ends": ends,
                    "plain": plain,
                    "special_rows": special_rows,
                    "special_starts": special_starts,
                    "special_ends": special_ends,
                    "event_items": event_items,
                    "event_refs": event_refs,
                    "range_starts": range_starts,
                    "range_ends": range_ends,
                    "range_rows": range_rows,
                    "vec_starts": vec_starts,
                    "vec_ends": vec_ends,
                    "vec_pos_by_row": vec_pos_by_row,
                    "deletion_memo_map": deletion_memo_map,
                }
                # Conservative byte accounting so cohort SV indexes stay within _SV_COHORT_CACHE_BYTES.
                est_bytes = (
                    starts.nbytes + ends.nbytes + plain.nbytes
                    + special_rows.nbytes + special_starts.nbytes + special_ends.nbytes
                    + range_starts.nbytes + range_ends.nbytes + range_rows.nbytes
                    + (vec_starts.nbytes + vec_ends.nbytes if vec_starts is not None else 0)
                    + len(molecule_indices) * 160
                    + len(vec_pos_by_row) * 72
                    + len(event_items) * 64
                    + len(deletion_memo_map or ()) * 80
                    + n_reads * 24 + 4096
                )
                cohort_cache[cache_key] = _SvCohortIndexEntry(built_idx, est_bytes)
                try:
                    weakref.finalize(_cohort_cache_host, cohort_cache.pop, cache_key, None)
                except TypeError:
                    pass
        memo_token = _deletion_memo.set(deletion_memo_map) if deletion_memo_map is not None else None
        try:
            return _summarize_clusters(reads, clusters, clips, competition, mol_keys, molecule_indices, single, starts, ends, plain,
                                       special_rows, special_starts, special_ends,
                                       event_items, event_refs, range_starts, range_ends, range_rows,
                                       margin=margin, scope=scope, min_len=min_len, chrom=chrom,
                                       conflict_options=conflict_options, fast=fast,
                                       pure_starts=vec_starts, pure_ends=vec_ends,
                                       pure_pos_by_row=vec_pos_by_row, activity=_sv_act)
        finally:
            if memo_token is not None:
                _deletion_memo.reset(memo_token)


def _summarize_clusters(reads, clusters, clips, competition, mol_keys, molecule_indices, single, starts, ends, plain,
                        special_rows, special_starts, special_ends,
                        event_items, event_refs, range_starts, range_ends, range_rows, *, margin, scope, min_len, chrom,
                        conflict_options, fast, pure_starts=None, pure_ends=None, pure_pos_by_row=None, activity=None):
    """sv_summary_for_reads' per-target classification over its indexes."""
    import numpy as np
    try:
        from services.background_work import checkpoint
    except ImportError:   # pragma: no cover - the SV module alone
        checkpoint = None
    out_clusters = []
    multi_bundles = {} if fast else None
    clip_targets_memo = {} if fast else None
    unique_segments_fn = None
    n_clusters = len(clusters)
    for ci, c in enumerate(clusters):
        if activity is not None and n_clusters > 1:
            activity.set_progress(ci, n_clusters, unit="clusters", phase="computing SV summary")
        t, ref, length, cend = c["t"], c["ref"], c["len"], c["end"]
        ulo, uhi = c.get('uncertainty', (ref, ref))
        bounds = [target.get('uncertainty', (target['ref'], target['ref'])) for target in competition
                  if target['t'] == t and events_match(t, target['ref'], target['len'], ref, length)]
        # Include the displayed cluster's own uncertainty bounds alongside matching competition targets
        # so plain, special, vectorized, and scalar allele classification all use one authoritative interval.
        u = (min([ref, ulo] + [b[0] for b in bounds]), max([ref, uhi] + [b[1] for b in bounds]))
        req_a, req_b = u[0] - margin, cend + u[1] - ref + margin
        candidates = set(plain[(starts <= req_a) & (ends >= req_b)].tolist()) if len(plain) else set()
        if len(special_rows):
            maybe_special = special_rows[(special_starts <= req_a) & (special_ends >= req_b)]
            candidates.update(int(i) for i in maybe_special if read_spans(reads[int(i)], req_a, req_b))
        # A matching CIGAR length is at most target_length / (1 - length_tol).
        # Also includes every eligible insertion clip or deletion clip+SA.
        tol = max(insertion_clip_tolerance(length), breakpoint_tolerance(length / (1 - SV_LENGTH_TOL_FRAC)))
        # An observed allele can have a distant canonical point while its
        # equivalent placements overlap this target. Index both interval axes.
        if len(range_rows):
            candidates.update(range_rows[(range_starts <= u[1] + tol) & (range_ends >= u[0] - tol)].tolist())
        offsets = tuple(dict.fromkeys((0, length, cend - ref))) if t == "D" else (0,)
        for offset in offsets:
            lo = bisect.bisect_left(event_refs, u[0] + offset - tol)
            hi = bisect.bisect_right(event_refs, u[1] + offset + tol)
            candidates.update(i for _r, i in event_items[lo:hi])
        # A selected segment brings its molecule's other local alignments too.
        candidates.update(j for i in tuple(candidates) for j in molecule_indices[mol_keys[i]])
        if checkpoint is not None:
            checkpoint()
        pure_ref_informative = 0
        if pure_starts is not None and len(pure_starts):
            vec_spans = (pure_starts <= req_a) & (pure_ends >= req_b)
            pure_ref_informative = int(np.count_nonzero(vec_spans))
            if candidates and pure_ref_informative and pure_pos_by_row:
                for i in candidates:
                    vpos = pure_pos_by_row.get(i)
                    if vpos is not None and vec_spans[vpos]:
                        pure_ref_informative -= 1
        # A one-row molecule (no other alignment) is its own winner: classified directly, without
        # classify_molecules' bundle bookkeeping (most reads of a deep view; the call is classify_molecules' own).
        single_rows = [i for i in candidates if single[i]] if fast else []
        calls = {}
        if single_rows:
            candidates.difference_update(single_rows)
            for n, i in enumerate(sorted(single_rows)):
                if checkpoint is not None and not n & 511:
                    checkpoint()
                read = reads[i]
                allele, evidence = classify_allele_evidence(
                    read, t, ref, length, margin, chrom=read.get('file_chrom', chrom), targets=competition,
                    include_putative=False, conflict_options=conflict_options, target_end=cend, uncertainty=u,
                    _clip_targets_memo=clip_targets_memo)
                calls[mol_keys[i]] = {'allele': allele, 'evidence': evidence}
        if candidates:
            if multi_bundles is not None:
                if unique_segments_fn is None:
                    from services.sv_molecules import unique_segments as unique_segments_fn
                for i in candidates:
                    rid = mol_keys[i]
                    if rid not in multi_bundles:
                        raw_bundle = [
                            (alignment, None)
                            for j in molecule_indices[rid]
                            for alignment in ([reads[j]] if reads[j].get('live_lift') else reads[j].get('sv_alignments') or [reads[j]])
                        ]
                        if len(raw_bundle) > 1:
                            segs = unique_segments_fn([r for r, _ in raw_bundle])
                            multi_bundles[rid] = [({**r, 'sv_segments': segs}, item) for r, item in raw_bundle]
                        else:
                            multi_bundles[rid] = raw_bundle
            calls.update(classify_molecules(((reads[i], None) for i in sorted(candidates)),
                                            t=t, ref=ref, length=length, margin=margin, chrom=chrom,
                                            targets=competition, target_end=cend, include_putative=False,
                                            conflict_options=conflict_options, uncertainty=u,
                                            _prepared_bundles=multi_bundles,
                                            _clip_targets_memo=clip_targets_memo))
        carriers = [call for call in calls.values() if call["allele"] == 0]
        out_clusters.append({
            **{key: c[key] for key in ('ref_len', 'alt_len', 'raw_ref', 'uncertainty') if key in c},
            "id": f"{t}:{ref}:{length}", "t": t, "ref": ref, "len": length, "end": cend,
            "support": len(carriers), "informative": pure_ref_informative + sum(call["allele"] < 2 for call in calls.values()),
            "confirmed": len(carriers),
            "putative": sum((call['evidence'] or {}).get('level') == 'putative' for call in calls.values()),
            "conflicting": sum((call['evidence'] or {}).get('level') == 'conflicting' for call in calls.values()),
            "ambiguous": sum((call['evidence'] or {}).get('level') == 'ambiguous' for call in calls.values()),
            "sa_support": sum(call["evidence"]["kind"] == "sa" for call in carriers),
            "clip_support": sum(call["evidence"]["kind"] == "clip" for call in carriers),
        })
    if activity is not None and n_clusters > 1:
        activity.set_progress(n_clusters, n_clusters, unit="clusters", phase="computing SV summary")
    out_clusters.sort(key=lambda c: (c["ref"], c["t"]))
    if checkpoint is not None:
        checkpoint()   # a cancelled pass publishes nothing
    return {
        "min_len": int(min_len), "margin": int(margin), "scope": scope,
        "conflict_options": normalize_conflict_options(conflict_options),
        "n_reads": len(molecule_indices), "clusters": out_clusters, "clips": clips,
        "evidence_targets": [{key: c[key] for key in ('t', 'ref', 'len', 'uncertainty') if key in c} for c in competition],
    }


def allele_label(t: str, ref: int, length: int, chrom: str) -> str:
    """'DEL 1.8 kb @ chr2L:1,234,567' for the split's group source."""
    kind = "DEL" if t == "D" else "INS"
    if length >= 1000:
        size = f"{length / 1000:.1f} kb"
    else:
        size = f"{length} bp"
    return f"{kind} {size} @ {chrom}:{ref + 1:,}"


# Allele fields no display consumer reads (the browser draws, highlights and
# matches carriers from t/ref/len/uncertainty/raw anchors/alt_len/ref_len).
# Server-side analyses (Variants, splits, the insertion lens) read them from
# the cached reads, never from a display payload; they stay there.
_DISPLAY_DROPPED_EVENT_KEYS = frozenset(('alt_seq', 'ref_seq', 'inserted_len', 'deleted_len', 'net_len', 'normalized'))


def _display_events(events):
    if not any(_DISPLAY_DROPPED_EVENT_KEYS.intersection(ev) for ev in events if isinstance(ev, dict)):
        return events
    return [{k: v for k, v in ev.items() if k not in _DISPLAY_DROPPED_EVENT_KEYS} if isinstance(ev, dict) else ev
            for ev in events]


def finalize_sv_payload(display_reads: Sequence[dict], start: int, end: int, min_len: int) -> list[dict]:
    """Filter drawn events, retaining full ``sv_evidence`` for highlighting.
    Cached reads are never mutated: a read whose events change is copied.
    Display events leave out allele fields no display consumer reads
    (``_DISPLAY_DROPPED_EVENT_KEYS``)."""
    out = []
    for read in display_reads:
        events = read.get("sv") if isinstance(read, dict) else None
        if events is None:
            out.append(read)
            continue
        kept = sv_events_in_view(events, start, end, min_len)
        wire = _display_events(events)
        if kept is None or len(kept) != len(events):
            read = {**read, "sv_evidence": wire}
        if kept is None:
            read = {key: value for key, value in read.items() if key != "sv"}
        elif len(kept) != len(events):
            read = {**read, "sv": _display_events(kept)}
        elif wire is not events:
            read = {**read, "sv": wire}
        out.append(read)
    return out


def sv_extraction_floor(min_len: int) -> int:
    """Fixed evidence floor, independent of the requested display cutoff."""
    return SV_EVIDENCE_FLOOR
