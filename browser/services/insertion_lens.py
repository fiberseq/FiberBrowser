"""Insertion lens: the chromatin inside a large insertion, in insertion-local coordinates.

FiberHMM calls and MM/ML marks are in query coordinates, and the read track
places them on the genome through the CIGAR, so every inserted base collapses
onto the insertion's anchor. The lens instead gives each carrier read its own
axis, with the left breakpoint at 0:

    left flank  [-F, 0)       reference bases before the left breakpoint
    insert      [0, L_i)      the read's inserted bases (SEQ frame)
    right flank [L_i, L_i+F)  reference bases from the right breakpoint on

It does so without a second parser. Each carrier is copied with the chosen
insertion turned into an aligned block (``I`` -> ``M``, MD spliced to match)
and run through the normal compact-read loader via a one-read stub BAM
handle. Tag frames (molecular/SEQ, both strands), MA/AQ layers, legacy
ns/nl/as/al, MM/ML marks and deamination are therefore exactly what the read
track would draw, only placed in a window where the insert has coordinates.
Intervals are then split at the breakpoints (a call straddling one keeps its
whole size and is listed in ``straddles``).

Reference (non-carrier) reads that span the site go through the same loader
unspliced, so their flanks sit on the same axis with ``L_i = 0``.

Which reads are carriers, reference or neither is decided by the SV module's
one rule (``sv_endpoint.classify_records`` over ``sv_events.carrier_evidence``),
so the lens and "Split by this SV" put the same reads in the same groups. A
carrier is either a CIGAR insertion (``kind: 'cigar'``, the whole insert) or a
read clipped at the breakpoint (``kind: 'clip'``): a soft clip holds part of the
insert (the start, ``partial: 'start'``, when the alignment ends at the
insertion; the end, ``partial: 'end'``, when it starts there) and is spliced in
like a CIGAR insertion; a hard clip (``hard: true``) has no inserted bases in
the record, so only its flank is drawn.
"""

from __future__ import annotations

from services.bam_handles import closing_iter as closing
import copy
import json
import math
import os
import re
import threading
import time

from services.sv_conflicts import normalize_conflict_options
from services.byte_cache import shared_cache
from services.sv_alleles import reference_key as _reference_key
from typing import Any, Callable, Iterable, Optional

from services.sv_events import (
    SV_LENGTH_TOL_FRAC,
    SV_SPAN_MARGIN,
    breakpoint_tolerance,
    cluster_sv_events,
    extract_sv_events,
    sv_extraction_floor,
    insertion_clip_tolerance,
    normalize_min_sv_len,
    sv_summary_for_reads,
    alignment_evidence,
)

DEFAULT_FLANK = 1000
MAX_FLANK = 5000
DEFAULT_TOLERANCE = 50
DEFAULT_MIN_LEN = 50
DEFAULT_MAX_CARRIERS = 300
DEFAULT_MAX_REFERENCE = 100
MAX_CLUSTER_REGION = 2_000_000

_S = 4
_H = 5
_M = 0
_I = 1
_REF_CONSUMING = (0, 2, 3, 7, 8)

# Position-bearing fields of a compact read (see compact_read_loader).
_POINT_FIELDS = ("methyl", "methyl_m6a", "methyl_m5c")
_PAIR_FIELDS = ("deam", "possible_deam_ct", "possible_deam_ga")
_IDENTITY_FIELDS = frozenset({
    "library_id", "reference_start", "reference_end", "alignment_orientation",
    "record_sha256", "alignment_occurrence",
})


# ---------------------------------------------------------------------------
# Choosing carriers


def insertion_span(cigartuples, reference_start: int, q: int, length: int) -> tuple[int, int]:
    """(reference position after the insertion's query span ``[q, q+len)``,
    number of ``I`` pieces in it): the span of a joined insertion consumes the
    few aligned reference bases between its pieces."""
    q_end = int(q) + int(length)
    ref = int(reference_start)
    qpos = 0
    pieces = 0
    for op, n in cigartuples or ():
        consumes_query = op in (0, 1, 4, 7, 8)
        consumes_ref = op in _REF_CONSUMING
        if op == _I and int(q) <= qpos < q_end:
            pieces += 1
        if consumes_query and qpos < q_end <= qpos + n:
            return (ref + (q_end - qpos if consumes_ref else 0)), max(1, pieces)
        if consumes_query:
            qpos += n
        if consumes_ref:
            ref += n
    return ref, max(1, pieces)


def resolve_cluster(records: Iterable, *, pos: int, tolerance: int, len_min: int,
                    len_max: Optional[int], reference=None, include_duplicates: bool = False,
                    include_qcfail: bool = False, molecule_groups=None, dataset_id: Optional[str] = None,
                    paths: Optional[list[str]] = None) -> Optional[dict]:
    """The insertion cluster at a clicked position (sv_events clustering, as
    the SV summary does): of the clusters within ``tolerance`` of ``pos`` and
    in the length range, the one with most carriers, nearest on ties."""
    import hashlib
    floor = normalize_min_sv_len(min(DEFAULT_MIN_LEN, int(len_min)))
    from services.sv_alleles import reference_session
    reference = reference_session(reference)  # one resolved FASTA handle for every record
    compact = []
    occ_by_path: dict[str, dict[str, int]] = {}
    for item in records:
        read = item[0]
        src_path = item[2] if len(item) > 2 else None
        if (getattr(read, "is_duplicate", False) and not include_duplicates
                or getattr(read, "is_qcfail", False) and not include_qcfail):
            continue
        events = extract_sv_events(read, sv_extraction_floor(floor), reference=reference)
        if events:
            entry = {"id": read.query_name, "sv": events}
            if src_path is not None:
                serialize = getattr(read, "to_string", None)
                sha = hashlib.sha256(serialize().encode("utf-8")).hexdigest() if callable(serialize) else None
                occ = 0
                if sha is not None:
                    p_occ = occ_by_path.setdefault(src_path, {})
                    occ = p_occ.get(sha, 0)
                    p_occ[sha] = occ + 1
                entry = {**entry, "_path": src_path, **({"_sha": sha, "_occ": occ} if sha is not None else {})}
            compact.append(entry)
    if molecule_groups and compact:
        from types import SimpleNamespace
        from services.sv_endpoint import _attach_qualified_sv_identities
        all_paths = list(paths) if paths is not None else list(dict.fromkeys(
            e["_path"] for e in compact if e.get("_path")
        ))
        ds_stub = SimpleNamespace(id=dataset_id or "dataset", paths=all_paths, molecule_groups=molecule_groups)
        compact = _attach_qualified_sv_identities(compact, ds_stub, molecule_groups_override=molecule_groups)
    clusters, _clips = cluster_sv_events(compact, pos - tolerance, pos + tolerance + 1, floor)
    best = None
    for c in clusters:
        if c["t"] != "I" or c["len"] < len_min or (len_max is not None and c["len"] > len_max):
            continue
        key = (-len(c["members"]), abs(c["ref"] - pos))
        if best is None or key < best[0]:
            best = (key, c)
    return {"t": "I", "ref": int(best[1]["ref"]), "len": int(best[1]["len"])} if best else None


def soft_clip_len(read, side: str) -> int:
    """Soft-clipped bases at one end (``L`` or ``R``): SEQ holds them."""
    if side == "L":
        return int(read.query_alignment_start or 0)
    return max(0, int(read.query_length or 0) - int(read.query_alignment_end or 0))


# ---------------------------------------------------------------------------
# Splicing a carrier


def _replacement_ops(cigartuples, reference_start, event):
    """Complete raw replacement, including zero-query boundary deletions."""
    q0 = int(event['q'])
    q1 = int(event.get('q_end', q0 + event['len']))
    r0 = event.get('raw_ref', event.get('ref'))
    r1 = event.get('raw_ref_end', event.get('ref_end'))
    q, ref, first = 0, reference_start, None
    for i, (op, n) in enumerate(cigartuples):
        if first is None and q == q0 and (op in (1, 2) if r0 is not None else op == 1) and (r0 is None or ref == r0):
            first = i
        q += n if op in (0, 1, 4, 7, 8) else 0
        ref += n if op in (0, 2, 3, 7, 8) else 0
        if first is not None and q == q1 and (r1 is None or ref == r1):
            return first, i + 1
    raise ValueError('replacement span does not end on CIGAR operation boundaries')


def splice_cigar(cigartuples: list[tuple[int, int]], reference_start: int, event: dict) -> list[tuple[int, int]]:
    """Replace the complete raw reference/query interval by aligned query bases."""
    first, last = _replacement_ops(cigartuples, reference_start, event)
    out = []
    for op, n in [*cigartuples[:first], (_M, int(event.get('q_end', event['q'] + event['len'])) - event['q']),
                  *cigartuples[last:]]:
        _append(out, op, n)
    return out


def _append(out: list[tuple[int, int]], op: int, length: int) -> None:
    if length <= 0:
        return
    if out and out[-1][0] == op and op == _M:
        out[-1] = (op, out[-1][1] + length)
    else:
        out.append((op, length))


_MD_TOKEN = re.compile(r"(\d+)|(\^[A-Za-z]+)|([A-Za-z])")


def _md_tokens(md: str) -> list[tuple[str, Any, int, int]]:
    """MD as (kind, value, start, end) in MD coordinates (reference bases the MD covers)."""
    tokens: list[tuple[str, Any, int, int]] = []
    pos = 0
    for number, deletion, mismatch in _MD_TOKEN.findall(md):
        if number:
            kind, value, span = "m", int(number), int(number)
        elif deletion:
            kind, value, span = "d", deletion[1:], len(deletion) - 1
        else:
            kind, value, span = "x", mismatch, 1
        tokens.append((kind, value, pos, pos + span))
        pos += span
    return tokens


def _md_clip(tokens, lo: int, hi: Optional[int], *, keep_deletions: bool = True) -> list[tuple[str, Any]]:
    kept: list[tuple[str, Any]] = []
    for kind, value, start, end in tokens:
        top = end if hi is None else min(end, hi)
        bottom = max(start, lo)
        if kind == "m":
            if top > bottom:
                kept.append(("m", top - bottom))
            continue
        inside = start >= lo and (hi is None or end <= hi)
        if inside:
            if kind == "x" or keep_deletions:
                kept.append((kind, value))
        elif top > bottom:
            raise ValueError("an MD deletion crosses an operation boundary")
    return kept


def _md_string(tokens: list[tuple[str, Any]]) -> str:
    parts: list[str] = []
    pending = 0
    for kind, value in tokens:
        if kind == "m":
            pending += value
            continue
        parts.append(str(pending))
        pending = 0
        parts.append(("^" + value) if kind == "d" else value)
    parts.append(str(pending))
    return "".join(parts)


def splice_md(md: str, cigartuples: list[tuple[int, int]], event: dict, *, reference_start=0) -> str:
    """MD for the spliced alignment (``splice_cigar``).

    MD covers the bases of M/=/X and D operations (not N). Inside the merged
    insert span, inserted bases become matches (there is no reference for them),
    bases of matched bridge operations keep their mismatches (they are aligned to
    the reference), and the span's deletions disappear (the spliced block has no
    deletion). Outside the span the MD is unchanged.
    """
    tokens = _md_tokens(md)
    first, last = _replacement_ops(cigartuples, reference_start, event)
    md_pos = 0
    out = []
    for i, (op, n) in enumerate(cigartuples):
        span = n if op in (0, 2, 7, 8) else 0
        if i == first:
            out.extend(_md_clip(tokens, 0, md_pos))
        if first <= i < last:
            if op == _I:
                out.append(('m', n))
            elif op in (0, 7, 8):
                out.extend(_md_clip(tokens, md_pos, md_pos + n))
        md_pos += span
        if i == last - 1:
            out.extend(_md_clip(tokens, md_pos, None))
    return _md_string(out)


def splice_read(read, event: dict):
    """A copy of ``read`` whose chosen insertion is aligned (``I`` -> ``M``)."""
    spliced = copy.copy(read)
    if event.get('sequence_method') == 'split_alignment':
        # The junction establishes the whole insert, but the distal part of
        # this record's clip is reference sequence from another alignment.
        # Give coordinates only to the insert and the observed primary flank.
        q, out = 0, []
        lo, hi = event['q'], event['q'] + event['len']
        for op, n in read.cigartuples:
            if op == _S and q <= lo < hi <= q + n:
                _append(out, _S, lo - q)
                _append(out, _M, hi - lo)
                _append(out, _S, q + n - hi)
            else:
                _append(out, op, n)
            if op in (0, 1, 4, 7, 8):
                q += n
        spliced.cigartuples = out
        if event['side'] == 'L':
            spliced.reference_start = event['ref']
        if read.has_tag('MD'):
            spliced.set_tag('MD', _md_pad(str(read.get_tag('MD')), event['len'], event['side']), value_type='Z')
        return spliced
    spliced.cigartuples = splice_cigar(list(read.cigartuples), read.reference_start, event)
    if read.has_tag("MD"):
        try:
            md = splice_md(str(read.get_tag("MD")), list(read.cigartuples), event, reference_start=read.reference_start)
            spliced.set_tag("MD", md, value_type="Z")
        except Exception:
            spliced.set_tag("MD", None)
    return spliced


def _md_pad(md: str, matches: int, side: str) -> str:
    tokens = [(kind, value) for kind, value, _a, _b in _md_tokens(md)]
    pad = [("m", int(matches))]
    return _md_string(pad + tokens if side == "L" else tokens + pad)


def splice_clip(read, side: str):
    """A copy of ``read`` whose soft clip on ``side`` is aligned (``S`` -> ``M``):
    a right clip continues past the alignment end, a left clip starts
    ``soft`` bases before the alignment start. None when nothing is soft
    clipped there or the clip would start before the contig."""
    soft = soft_clip_len(read, side)
    if soft <= 0:
        return None
    cigar = list(read.cigartuples or ())
    order = range(len(cigar)) if side == "L" else range(len(cigar) - 1, -1, -1)
    index = next((i for i in order if cigar[i][0] == _S), None)
    if index is None:
        return None
    out: list[tuple[int, int]] = []
    for i, (op, length) in enumerate(cigar):
        _append(out, _M if i == index else op, length)
    spliced = copy.copy(read)
    if side == "L":
        start = int(read.reference_start) - soft
        if start < 0:
            return None
        spliced.reference_start = start
    spliced.cigartuples = out
    if read.has_tag("MD"):
        try:
            spliced.set_tag("MD", _md_pad(str(read.get_tag("MD")), soft, side), value_type="Z")
        except Exception:
            spliced.set_tag("MD", None)
    return spliced


_HEADER_DICTS: "dict[int, tuple[Any, dict]]" = {}


def _header_dict(bam) -> Any:
    """The handle's header as a dict, once per handle: the loader reads it
    three times per call (tag frames, consensus contracts), and converting a
    large header each time cost ~3 s over a 300-carrier lens."""
    header = bam.header
    cached = _HEADER_DICTS.get(id(bam))
    if cached is not None and cached[0] is header:
        return cached[1]
    try:
        value = header.to_dict() if hasattr(header, "to_dict") else header
    except Exception:
        return header
    if len(_HEADER_DICTS) > 64:
        _HEADER_DICTS.clear()
    _HEADER_DICTS[id(bam)] = (header, value)
    return value


class _OneReadHandle:
    """Enough of a ``pysam.AlignmentFile`` for the region loader to read one record."""

    def __init__(self, bam, read):
        self.header = _header_dict(bam)
        self.references = bam.references
        self._read = read

    def fetch(self, *_args, **_kwargs):
        yield self._read


# ---------------------------------------------------------------------------
# Lens-local coordinates and breakpoint splitting


def _shift_point_list(values, shift: int):
    return [int(v) - shift for v in values]


def to_lens_local(read_data: dict, flank: int) -> dict:
    """Shift every position of a compact read by ``-flank`` (left breakpoint -> 0).

    The record-identity fields (consensus projection) describe the spliced
    copy, not a BAM record, so they are left out."""
    out = {key: value for key, value in read_data.items() if key not in _IDENTITY_FIELDS}
    if isinstance(out.get("body_span"), (list, tuple)) and len(out["body_span"]) == 2:
        out["body_span"] = [int(out["body_span"][0]) - flank, int(out["body_span"][1]) - flank]
    if "intervals" in out:
        out["intervals"] = [[int(s) - flank, int(e) - flank, *rest] for s, e, *rest in out["intervals"]]
    if "fire" in out:
        out["fire"] = [[int(s) - flank, int(e) - flank, *rest] for s, e, *rest in out["fire"]]
    for field in _POINT_FIELDS:
        if field in out:
            out[field] = _shift_point_list(out[field], flank)
    for field in _PAIR_FIELDS:
        if field in out:
            out[field] = [[int(item[0]) - flank, *item[1:]] for item in out[field]]
    if "layers" in out:
        layers = {}
        for name, layer in out["layers"].items():
            layer = dict(layer)
            layer["intervals"] = [[int(s) - flank, int(e) - flank, *rest] for s, e, *rest in layer.get("intervals") or []]
            if layer.get("source_intervals"):
                # The unclipped call extents, in the same region-relative frame.
                layer["source_intervals"] = [
                    [int(s) - flank, int(e) - flank, *rest] for s, e, *rest in layer["source_intervals"]
                ]
            reach = layer.get("reach")
            if isinstance(reach, (list, tuple)) and len(reach) == 2:
                # the regularity window grid's reach (nucreg), region-relative like the intervals
                layer["reach"] = [int(reach[0]) - flank, int(reach[1]) - flank]
            layers[name] = layer
        out["layers"] = layers
    return out


def _split_intervals(intervals: list, breakpoints: list[int], layer: str,
                     straddles: list[dict]) -> tuple[list, list[int]]:
    """Split ``[s, e, size, ...]`` at ``breakpoints``; also return each piece's source index."""
    new_intervals: list = []
    origin: list[int] = []
    for index, interval in enumerate(intervals):
        s, e = int(interval[0]), int(interval[1])
        rest = list(interval[2:])
        cuts = [b for b in breakpoints if s < b < e]
        if cuts:
            straddles.append({
                "layer": layer, "start": s, "end": e,
                "size": rest[0] if rest else e - s,
                "side": "".join("L" if b == 0 else "R" for b in cuts),
            })
        bounds = [s, *cuts, e]
        for lo, hi in zip(bounds, bounds[1:]):
            new_intervals.append([lo, hi, *rest])
            origin.append(index)
    return new_intervals, origin


def _follow(values: list, origin: list[int]) -> list:
    return [values[i] if i < len(values) else None for i in origin]


def split_at_breakpoints(read_data: dict, insert_len: int) -> dict:
    """Split every interval of a lens-local read at 0 and ``insert_len``.

    Pieces keep the whole call's size (third slot), so a nucleosome straddling
    a breakpoint is still drawn and classified as a nucleosome on each side.
    Per-interval data follows its interval: the read's flat ``qualities``, a
    layer's channel-major ``qualities`` (``[channel][interval]``) and any other
    per-interval layer list (source intervals, names). The whole calls are
    listed in ``straddles``.
    """
    breakpoints = sorted({0, int(insert_len)})
    out = dict(read_data)
    straddles: list[dict] = []
    if out.get("intervals"):
        orig_intervals = out["intervals"]
        n = len(orig_intervals)
        out["intervals"], origin = _split_intervals(orig_intervals, breakpoints, "primary", straddles)
        if isinstance(out.get("qualities"), list):
            quals = out["qualities"]
            if len(quals) == n:
                out["qualities"] = _follow(quals, origin)
            else:
                # Flat qualities carry one value per positive footprint (iv[2] > 0), not per gap.
                pos_map = {}
                fp_idx = 0
                for idx, iv in enumerate(orig_intervals):
                    if len(iv) > 2 and iv[2] > 0:
                        pos_map[idx] = fp_idx
                        fp_idx += 1
                if fp_idx > 0 and len(quals) == fp_idx:
                    out["qualities"] = [
                        quals[pos_map[src]]
                        for src, iv in zip(origin, out["intervals"])
                        if len(iv) > 2 and iv[2] > 0 and src in pos_map
                    ]
    if out.get("fire"):
        out["fire"], _ = _split_intervals(out["fire"], breakpoints, "fire", straddles)
    if out.get("layers"):
        layers = {}
        for name, layer in out["layers"].items():
            layer = dict(layer)
            intervals = layer.get("intervals") or []
            n = len(intervals)
            layer["intervals"], origin = _split_intervals(intervals, breakpoints, name, straddles)
            for key, value in list(layer.items()):
                # reach: the nucreg window grid's [start, end), not a per-interval list (even with 2 intervals)
                if key in ("intervals", "quality_names", "reach") or not isinstance(value, list):
                    continue
                if key == "qualities":
                    layer[key] = [
                        _follow(channel, origin) if isinstance(channel, list) and len(channel) == n else channel
                        for channel in value
                    ]
                elif len(value) == n:
                    layer[key] = _follow(value, origin)
            layers[name] = layer
        out["layers"] = layers
    if straddles:
        out["straddles"] = straddles
    return out


# ---------------------------------------------------------------------------
# The endpoint workflow


_cache = shared_cache('profiles')
_cache_lock = threading.Lock()


def _file_stamp(path: str) -> tuple:
    try:
        stat = os.stat(path)
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (None, None)


def _strand(read) -> str:
    return "-" if read.is_reverse else "+"


def _evenly(items: list, limit: int) -> list:
    """At most ``limit`` items spread evenly over ``items`` (0: none)."""
    if limit <= 0:
        return []
    if len(items) <= limit:
        return list(items)
    step = len(items) / limit
    return [items[int(i * step)] for i in range(limit)]


_LENS_SCOPE = __import__("contextvars").ContextVar("lens_read_scope", default=None)


@__import__("contextlib").contextmanager
def lens_read_scope(include=None, exclude=None):
    """Within this block the lens reads only molecules named in ``include`` (None: every one) and none named in
    ``exclude`` (Hide read), by QNAME: a panel's displayed reads, before its caps sample them (Codex audit 63 G3 #13)."""
    token = _LENS_SCOPE.set((frozenset(map(str, include)) if include is not None else None,
                             frozenset(map(str, exclude or ()))))
    try:
        yield
    finally:
        _LENS_SCOPE.reset(token)


_LENS_VIEW = __import__("contextvars").ContextVar("lens_spanning_view", default=None)


def _scope_key():
    """The lens's read scope and Spanning view, for its cache key (a scoped lens is never another request's)."""
    scope = _LENS_SCOPE.get()
    view = _LENS_VIEW.get()
    return (None if scope is None else (None if scope[0] is None else tuple(sorted(scope[0])), tuple(sorted(scope[1]))), view)


def _site_records(bam_paths, chrom, start, end, *, bam_handle_getter, chrom_map, contig_links, include_duplicates=True,
                  include_qcfail=True, hide_uncalled=None, surviving_ids=None, strand=None):
    """(record, file chromosome, path, handle) of the primary alignments in ``[start, end)``.
    ``hide_uncalled``: Min footprints' uncalled-read rule (None: as the request asked, default hide); a molecule
    whose primary has no footprint calls is left out whole (bam_tags.record_passes_call_rule)."""
    from utils.chrom import resolve_reference_name
    from services.signal_evidence import signal_header, record_keeps_signal, request_hide_uncalled
    from services.bam_tags import record_passes_call_rule
    from services.read_strand import record_strand
    if hide_uncalled is None:
        hide_uncalled = request_hide_uncalled()
    if surviving_ids is not None and not surviving_ids:
        return

    for bam_path in bam_paths:
        bam = bam_handle_getter(bam_path)
        if bam is None:
            continue
        actual = resolve_reference_name(chrom, bam.references, chrom_map or {}, links=contig_links)
        if actual is None:
            continue
        provenance = signal_header(bam.header)
        from services.graph_lift import lift_hidden_predicate
        hidden = lift_hidden_predicate(getattr(bam, "header", None))
        from services.sv_molecules import molecule_bundles
        scope = _LENS_SCOPE.get()
        # Max gap (3.1.4's read policy): the records the read track leaves out for a terminal gap, by the loader's own
        # decision (merge audit 63 Codex 321 r1 #2).
        from services.signal_bam_input import window_gap_rejected
        from services.compact_read_loader import gap_record_key
        gone = window_gap_rejected(bam_path, actual, max(0, int(start)), int(end))

        def eligible(read, _path=bam_path):
            if read.is_unmapped or read.is_secondary:
                return None
            if hidden is not None and hidden(read):
                return None
            if scope is not None and ((scope[0] is not None and read.query_name not in scope[0]) or read.query_name in scope[1]):
                return None
            if surviving_ids is not None:
                allows = getattr(surviving_ids, "allows_record", None)
                if callable(allows):
                    if not allows(read, _path):
                        return False
                elif read.query_name not in surviving_ids:
                    return False
            if gone and gap_record_key(read) in gone:
                return False
            return (record_keeps_signal(read, provenance) and (include_duplicates or not getattr(read, 'is_duplicate', False))
                    and (include_qcfail or not getattr(read, 'is_qcfail', False))
                    and record_passes_call_rule(read, hide_uncalled))
        # Closed here, on this thread, however the read stops (as sv_endpoint._bam_records).
        from services.bam_handles import closing_iter as closing
        view = _LENS_VIEW.get()
        with closing(bam.fetch(actual, max(0, int(start)), int(end))) as fetched, \
                closing(molecule_bundles(fetched, eligible)) as bundles:
            for bundle in bundles:
                if view is not None or strand is not None:
                    primary = next((r for r in bundle if not r.is_supplementary), None)
                    if primary is None:
                        continue
                    if view is not None and not (primary.reference_start <= view[0] and (primary.reference_end or 0) >= view[1]):
                        continue
                    if strand is not None and record_strand(primary) != strand:
                        continue
                for read in bundle:
                    yield read, actual, bam_path, bam


def _empty_read(read) -> dict:
    """A row for a read the loader returned nothing for (no calls in the window)."""
    return {"id": read.query_name, "intervals": [], "no_calls": True}


_KIND_ORDER = {("cigar", None): 0, ("clip", "start"): 1, ("clip", "end"): 2, ("hard", "start"): 3, ("hard", "end"): 4}


def _carrier_plan(read, evidence: dict, cluster_len: int) -> dict:
    """How one carrier is drawn: which bases are its insert and where its axis starts."""
    if evidence['kind'] == 'sa' and evidence.get('level') == 'confirmed':
        left, right = evidence['junction']
        a, b = alignment_evidence(read)['sequence_span']
        lo, hi = int(left['q_end']), int(right['q_start'])
        if a <= lo < hi <= b:
            ref = int(left['pos']) + int(left['cigar_ref_len'])
            return {'kind': 'cigar', 'sequence_method': 'split_alignment', 'partial': None,
                    'ref': ref, 'ref_end': int(right['pos']), 'q': lo - a, 'len': hi - lo,
                    'allele_len': hi - lo, 'pieces': 1, 'side': evidence['clip']['side']}
    if evidence["kind"] == "cigar":
        event = evidence["event"]
        query_len = int(event.get('q_end', event['q'] + event['len'])) - int(event['q'])
        ref_end, pieces = insertion_span(read.cigartuples, read.reference_start, event["q"], query_len)
        ref_end = int(event.get('raw_ref_end', ref_end))
        return {"kind": "cigar", "partial": None, "ref": int(event.get('raw_ref', event["ref"])),
                "ref_end": ref_end, "q": int(event["q"]), 'allele_len': int(event['len']),
                'canonical_ref_len': event.get('ref_len', ref_end - int(event.get('raw_ref', event['ref']))),
                **({'canonical_alt_seq': event['alt_seq']} if event.get('normalized') else {}),
                "len": query_len, "pieces": pieces}
    clip = evidence["clip"]
    side = clip["side"]
    partial = "start" if side == "R" else "end"
    soft = soft_clip_len(read, side)
    plen = min(soft, int(cluster_len)) if soft > 0 else 0
    # A right clip's insert starts at its first clipped base; a left clip's ends at its last.
    q = int(clip["q"]) if side == "R" else soft - plen
    return {"kind": "clip" if soft > 0 else "hard", "partial": partial, "side": side, "ref": int(clip["ref"]),
            "ref_end": int(clip["ref"]), "q": q, "len": plen, "soft": soft, "clip_len": int(clip["len"])}


def classify_site(bam_paths, chrom, *, pos: int, tolerance: int = DEFAULT_TOLERANCE,
                  len_min: int = DEFAULT_MIN_LEN, len_max: Optional[int] = None,
                  ref: Optional[int] = None, length: Optional[int] = None, margin: int = SV_SPAN_MARGIN,
                  include_duplicates: bool = False, include_qcfail: bool = False, bam_handle_getter=None, chrom_map=None,
                  contig_links=None, reference=None, conflict_options=None,
                  molecule_groups=None, dataset_id: Optional[str] = None,
                  surviving_ids=None, strand=None) -> dict:
    """The insertion at a site and its reads: ``{success, ref, length, margin, carriers:
    [(plan, record, path, handle)], reference: [(record, path, handle)], excluded}``.

    ``ref``/``length``: the insertion (an SV summary cluster, as "Split by this SV" gets
    it). Without them the cluster is found at ``pos`` (within ``tolerance``, length in
    ``[len_min, len_max]``); either way the reads are then classified by
    ``sv_endpoint.classify_records`` for that insertion (the lens and the alt-allele panel
    take the same carriers)."""
    from services.sv_endpoint import classify_records

    if bam_handle_getter is None:
        from services.bam_handles import get_bam_handle as bam_handle_getter
    records = dict(bam_handle_getter=bam_handle_getter, chrom_map=chrom_map, contig_links=contig_links,
                   include_duplicates=include_duplicates, include_qcfail=include_qcfail, surviving_ids=surviving_ids,
                   strand=strand)
    if ref is None or length is None:
        # The site's records are closed on this thread if the consumer stops part-way (_site_records).
        with closing(_site_records(bam_paths, chrom, pos - tolerance - 1, pos + tolerance + 1, **records)) as site:
            cluster = resolve_cluster(
                site, pos=int(pos), tolerance=int(tolerance), len_min=int(len_min), len_max=len_max, reference=reference,
                include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                molecule_groups=molecule_groups, dataset_id=dataset_id, paths=list(bam_paths),
            )
        if cluster is None:
            return {"success": False, "error": (
                f"No insertion of {int(len_min)} bp or more within {int(tolerance)} bp of "
                f"{chrom}:{int(pos) + 1:,}")}
        ref, length = cluster["ref"], cluster["len"]
    ref = int(ref)
    length = int(length)
    margin = max(0, int(margin))
    # A matching event may be up to 1 / (1 - 20%) times as long, and its
    # breakpoint tolerance follows the longer length (events_match).
    longest = math.ceil(length / (1 - SV_LENGTH_TOL_FRAC)) + 1
    reach = int(math.ceil(max(margin, insertion_clip_tolerance(length), breakpoint_tolerance(longest)))) + 1
    with closing(_site_records(bam_paths, chrom, min(ref - reach, pos - tolerance - 1), max(ref + reach, pos + tolerance + 1), **records)) as site:
        by_name = classify_records(
            site, t="I", ref=ref, length=length, margin=margin, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
            reference=reference, conflict_options=conflict_options,
            molecule_groups=molecule_groups, dataset_id=dataset_id, paths=list(bam_paths),
        )

    carriers_all = []
    reference_all = []
    excluded = {"other_insert": 0, "not_informative": 0}
    for name, entry in by_name.items():
        read, _file_chrom, path, bam = entry["record"]
        ev = entry.get("evidence") or {}
        if ev.get("level") is not None and ev.get("kind") in ("cigar", "sa", "clip"):
            plan = {**_carrier_plan(read, ev, length), 'evidence_level': ev['level'], 'evidence_reason': ev.get('reason'),
                    'evidence_bundle': [call['read'] for call in entry['evidence_bundle']]}
            carriers_all.append((plan, read, path, bam))
        elif entry["allele"] == 1:
            reference_all.append((read, path, bam))
        elif (entry["evidence"] or {}).get("kind") == "other":
            excluded["other_insert"] += 1
        else:
            excluded["not_informative"] += 1
    return {"success": True, "ref": ref, "length": length, "margin": margin, "carriers": carriers_all,
            "reference": reference_all, "excluded": excluded}


def build_lens(
    bam_paths: list[str],
    chrom: str,
    *,
    pos: int,
    tolerance: int = DEFAULT_TOLERANCE,
    len_min: int = DEFAULT_MIN_LEN,
    len_max: Optional[int] = None,
    ref: Optional[int] = None,
    length: Optional[int] = None,
    margin: int = SV_SPAN_MARGIN,
    flank: int = DEFAULT_FLANK,
    max_carriers: int = DEFAULT_MAX_CARRIERS,
    max_reference: int = DEFAULT_MAX_REFERENCE,
    consensus: bool = True,
    include_sequences: bool = False,
    loader: Optional[Callable[..., list]] = None,
    loader_kwargs: Optional[dict] = None,
    bam_handle_getter=None,
    chrom_map=None,
    contig_links=None,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    daf: bool = False,
    reference=None,
    conflict_options=None,
    molecule_groups=None,
    dataset_id: Optional[str] = None,
    quality_filters=None,
    surviving_ids=None,
    strand=None,
) -> dict:
    """The lens payload for one insertion across ``bam_paths``.

    ``daf``: a DAF dataset (DddA/DddB), whose consensus is FiberHMM's DAF-aware one when
    the FiberHMM this Browser runs provides it (else, and for Fiber-seq, a majority vote);
    ``consensus.method`` says which.

    ``ref``/``length``: the insertion (an SV summary cluster, as "Split by this
    SV" gets it). Without them the cluster is found at ``pos`` (within
    ``tolerance``, length in ``[len_min, len_max]``); either way the reads are
    then classified by ``sv_endpoint.classify_records`` for that insertion."""
    from services.compact_read_loader import _build_compact_reads_from_bam_region
    from services.read_quality_filters import apply_quality_filters, quality_filters_apply_to

    if bam_handle_getter is None:
        from services.bam_handles import get_bam_handle as bam_handle_getter
    loader = loader or _build_compact_reads_from_bam_region
    loader_kwargs = dict(loader_kwargs or {})
    flank = max(0, min(int(flank), MAX_FLANK))
    qfilters = list(quality_filters or [])
    started = time.perf_counter()
    records = dict(bam_handle_getter=bam_handle_getter, chrom_map=chrom_map, contig_links=contig_links)

    site = classify_site(bam_paths, chrom, pos=pos, tolerance=tolerance, len_min=len_min, len_max=len_max,
                         ref=ref, length=length, margin=margin, include_duplicates=include_duplicates, include_qcfail=include_qcfail, reference=reference, conflict_options=conflict_options,
                         molecule_groups=molecule_groups, dataset_id=dataset_id, surviving_ids=surviving_ids, strand=strand, **records)
    if not site["success"]:
        return site
    ref, length, margin = site["ref"], site["length"], site["margin"]
    carriers_all, reference_all, excluded = site["carriers"], site["reference"], site["excluded"]
    total_carriers = len(carriers_all)
    total_reference = len(reference_all)
    counts = {"cigar": 0, "clip": 0, "hard": 0}
    for plan, *_rest in carriers_all:
        counts[plan["kind"]] += 1

    # Evenly over the kinds and lengths, so a cap keeps their proportions.
    carriers_all.sort(key=lambda item: (_KIND_ORDER[(item[0]["kind"], item[0]["partial"])], item[0]["len"],
                                        item[1].query_name, item[2]))
    carriers_out: list[dict] = []
    full_seqs: list[str] = []
    canonical_seqs: list[str] = []
    daf_compatible = True
    full_records: list[tuple] = []
    full_entries: list[dict] = []
    partial_items: list[tuple[str, str]] = []
    partial_entries: list[dict] = []
    for plan, read, bam_path, bam in _evenly(carriers_all, max_carriers):
        ins_len = int(plan["len"])
        if plan["kind"] == "cigar":
            source = splice_read(read, plan)
            origin = plan["ref"]
        elif plan["kind"] == "clip":
            source = splice_clip(read, plan["side"])
            origin = plan["ref"] if plan["partial"] == "start" else plan["ref"] - ins_len
        else:
            source = None
            origin = plan["ref"]
        if source is None:
            # Hard clip (or a soft clip that cannot be placed): its flank only.
            source = read
            ins_len = 0
            origin = plan["ref"]
            plan = {**plan, "kind": "hard", "len": 0}
        loaded = loader(
            bam_path, chrom, origin - flank, origin + ins_len + flank,
            spanning_only=False,
            bam_handle_getter=lambda _p, _bam=bam, _r=source: _OneReadHandle(_bam, _r),
            chrom_map=chrom_map, contig_links=contig_links,
            include_duplicates=True, include_qcfail=True,
            **loader_kwargs,
        )
        raw_read = loaded[0] if loaded else None
        if raw_read is not None and qfilters and quality_filters_apply_to(raw_read):
            raw_read = apply_quality_filters(raw_read, qfilters, drop_empty_primary=(surviving_ids is None))
            if raw_read is None:
                continue
        entry = {
            "id": read.query_name,
            "strand": _strand(read),
            "kind": "cigar" if plan["kind"] == "cigar" else "clip",
            "evidence_level": plan['evidence_level'], "evidence_reason": plan.get('evidence_reason'),
            "evidence_bundle": plan['evidence_bundle'],
            "ref": int(plan["ref"]),
            "ref_end": int(plan["ref_end"]),
            "q": int(plan["q"]),
            "len": ins_len,
            "inserted_len": plan.get('allele_len', ins_len),
            # A carrier with no calls in the window still gets its (empty) row.
            "read": split_at_breakpoints(to_lens_local(raw_read if raw_read is not None else _empty_read(read), flank), ins_len),
        }
        if plan["kind"] == "cigar":
            entry["pieces"] = int(plan["pieces"])
        else:
            entry["partial"] = plan["partial"]
            entry["clip_len"] = int(plan["clip_len"])
            if plan["kind"] == "hard":
                entry["hard"] = True
            if read.has_tag("SA"):
                entry["sa"] = True
        carriers_out.append(entry)
        if ins_len > 0:
            seq = read.query_sequence or ""
            insert = seq[plan["q"]:plan["q"] + ins_len]
            if include_sequences:
                entry["seq"] = insert
            if plan["kind"] == "cigar":
                full_seqs.append(insert)  # knots remain on the observed query axis
                canonical = plan.get('canonical_alt_seq', insert)
                canonical_seqs.append(canonical)
                daf_compatible &= canonical == insert or (plan['ref_end'] == plan['ref'] and len(canonical) == ins_len)
                full_records.append((read, plan["q"], ins_len, canonical))
                full_entries.append(entry)
            else:
                partial_items.append((insert, plan["partial"]))
                partial_entries.append(entry)

    reference = sorted(reference_all, key=lambda item: (item[0].query_name, item[1]))
    reference_out: list[dict] = []
    for read, bam_path, bam in _evenly(reference, max_reference):
        loaded = loader(
            bam_path, chrom, ref - flank, ref + flank,
            spanning_only=False,
            bam_handle_getter=lambda _p, _bam=bam, _r=read: _OneReadHandle(_bam, _r),
            chrom_map=chrom_map, contig_links=contig_links,
            include_duplicates=True, include_qcfail=True,
            **loader_kwargs,
        )
        raw_read = loaded[0] if loaded else None
        if raw_read is not None and qfilters and quality_filters_apply_to(raw_read):
            raw_read = apply_quality_filters(raw_read, qfilters, drop_empty_primary=(surviving_ids is None))
            if raw_read is None:
                continue
        reference_out.append({
            "id": read.query_name,
            "strand": _strand(read),
            "ref": ref,
            "ref_end": ref,
            "len": 0,
            "read": split_at_breakpoints(to_lens_local(raw_read if raw_read is not None else _empty_read(read), flank), 0),
        })

    lengths = sorted(e["len"] for e in full_entries)
    payload: dict[str, Any] = {
        "success": True,
        "chrom": chrom,
        "flank": flank,
        "site": {
            "pos": int(pos),
            "tolerance": int(tolerance),
            "len_min": int(len_min),
            "len_max": int(len_max) if len_max is not None else None,
        },
        # The insertion the reads were classified for: what "Split by this SV" takes.
        "sv": {"t": "I", "ref": ref, "len": length, "margin": margin},
        "cluster": {
            "ref": ref,
            "len": length,
            "alt_len": lengths[len(lengths) // 2] if lengths else length,
            "ref_len": sorted(p['ref_end'] - p['ref'] for p, *_ in carriers_all if p['kind'] == 'cigar')[
                counts['cigar'] // 2] if counts['cigar'] else 0,
            "len_lo": lengths[0] if lengths else length,
            "len_hi": lengths[-1] if lengths else length,
            "carriers": sum(p['evidence_level'] == 'confirmed' for p, *_ in carriers_all),
            "confirmed": sum(p['evidence_level'] == 'confirmed' for p, *_ in carriers_all),
            "putative": sum(p['evidence_level'] == 'putative' for p, *_ in carriers_all),
            "conflicting": sum(p['evidence_level'] == 'conflicting' for p, *_ in carriers_all),
            "ambiguous": sum(p['evidence_level'] == 'ambiguous' for p, *_ in carriers_all),
            "evidence_total": total_carriers,
            "cigar": counts["cigar"],
            "clipped": counts["clip"] + counts["hard"],
            "hard": counts["hard"],
            "reference": total_reference,
        },
        "carriers": carriers_out,
        "reference": reference_out,
        "excluded": excluded,
        "truncated": {
            "carriers": max(0, total_carriers - min(total_carriers, max_carriers)),
            "reference": max(0, total_reference - min(total_reference, max_reference)),
        },
    }
    if consensus and full_seqs:
        from services.insertion_consensus import reconstruct_lens
        from services.reconstruction_budget import ResourceResult
        cons_started = time.perf_counter()
        try:
            reconstruction = reconstruct_lens(full_seqs, canonical_seqs, partial_items,
                                               records=full_records, daf=daf, daf_compatible=daf_compatible)
        except ResourceResult as exc:
            payload['consensus_resource'] = exc.payload()
            payload['seconds'] = round(time.perf_counter() - started, 3)
            return payload  # ordinary geometry, previews and chromatin remain available
        cons, daf_consensus = reconstruction['full'], reconstruction['daf']
        method, why_not = reconstruction['method'], reconstruction['fallback']
        for entry, read_cons in zip(full_entries, cons["reads"]):
            entry["knots"] = read_cons["knots"]
            entry["identity"] = read_cons["identity"]
        if partial_items and cons["seq"]:
            for entry, read_cons in zip(partial_entries, reconstruction['partials']):
                entry["knots"] = read_cons["knots"]
                entry["identity"] = read_cons["identity"]
        from services.insertion_consensus import METHOD_LABELS
        payload["consensus"] = {
            "status": "complete",
            "budget_version": "reconstruction:v1",
            "alignment_algorithm": reconstruction['alignment_algorithm'],
            "alignment_algorithms": reconstruction['alignment_algorithms'],
            "sampling": {"policy": "evenly_by_record_key" if daf_consensus else "evenly_by_length",
                         "input_count": len(full_seqs), "max_reads": 200 if daf_consensus else 32},
            "seq": cons["seq"],
            "length": len(cons["seq"]),
            "n_reads": (daf_consensus["carriers_ct"] + daf_consensus["carriers_ga"]) if daf_consensus
            else min(len(full_seqs), 32),
            "seconds": round(time.perf_counter() - cons_started, 3),
            "method": method,
            "method_label": METHOD_LABELS[method],
        }
        if daf_consensus:
            payload["consensus"].update({k: daf_consensus[k] for k in ("confident_fraction", "carriers_ct",
                                                                         "carriers_ga")})
        if daf and why_not:
            payload["consensus"]["fallback"] = why_not
    if daf:
        run_report = run_insert_report(bam_paths, chrom, ref, length)
        if run_report:
            payload["run_consensus"] = run_report
    payload["seconds"] = round(time.perf_counter() - started, 3)
    return payload


def find_clusters(
    bam_paths: list[str],
    chrom: str,
    start: int,
    end: int,
    *,
    min_len: int = DEFAULT_MIN_LEN,
    tolerance: int = DEFAULT_TOLERANCE,
    bam_handle_getter=None,
    chrom_map=None,
    contig_links=None,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    tile_cache=None,
    reference=None,
    conflict_options=None,
    hidden_reads=None,
    molecule_groups=None,
    dataset_id: Optional[str] = None,
    read_ids=None,
    strand=None,
    surviving_ids=None,
) -> list[dict]:
    """Insertions (>= ``min_len``) in ``[start, end)`` as the SV summary
    clusters them, with their clipped carriers counted (``clip_support``).
    ``tolerance`` is accepted for old callers; clustering uses the SV rule.
    ``tile_cache`` (a ``ResultCache``): reuse the reads' SV events of fixed
    tiles already read, so a panned view reads only its new part."""
    if bam_handle_getter is None:
        from services.bam_handles import get_bam_handle as bam_handle_getter
    min_len = max(1, int(min_len))
    # Extract at the clip floor too, so clipped carriers are seen.
    floor = normalize_min_sv_len(min(DEFAULT_MIN_LEN, min_len))
    if tile_cache is not None and bam_paths and all(_file_stamp(p)[0] is not None for p in bam_paths):
        compact = _tiled_sv_reads(bam_paths, chrom, start, end, floor, tile_cache=tile_cache,
                                  bam_handle_getter=bam_handle_getter, chrom_map=chrom_map,
                                  contig_links=contig_links, include_duplicates=include_duplicates, include_qcfail=include_qcfail, reference=reference)
    else:
        compact = [item for _key, item in _sv_reads(bam_paths, chrom, start, end, floor, bam_handle_getter=bam_handle_getter,
                                                   chrom_map=chrom_map, contig_links=contig_links,
                                                   include_duplicates=include_duplicates, include_qcfail=include_qcfail, reference=reference)]
    if read_ids is not None:
        inc = frozenset(map(str, read_ids))
        compact = [item for item in compact if str(item.get("id", "")) in inc]
    if hidden_reads:
        # Hide read (merge audit 63 Codex 321 r2 #6): after the tiles, which never depend on it.
        from services.figure.tracks.reads import strip_segment_suffix
        gone = frozenset(str(x) for x in hidden_reads if x)
        compact = [item for item in compact
                   if not (str(item.get("id", "")) in gone or strip_segment_suffix(str(item.get("id", ""))) in gone)]
    if strand is not None:
        compact = [item for item in compact if item.get("_strand") == strand]
    if surviving_ids is not None:
        allows = getattr(surviving_ids, "allows_entry", None)
        if callable(allows):
            compact = [item for item in compact if allows(item)]
        else:
            compact = [item for item in compact if str(item.get("id", "")) in surviving_ids]
    if molecule_groups and compact:
        from types import SimpleNamespace
        from services.sv_endpoint import _attach_qualified_sv_identities
        ds_stub = SimpleNamespace(id=dataset_id or "dataset", paths=list(bam_paths), molecule_groups=molecule_groups)
        compact = _attach_qualified_sv_identities(compact, ds_stub, molecule_groups_override=molecule_groups)
    summary = sv_summary_for_reads(compact, start, end, floor, chrom=chrom, conflict_options=conflict_options) or {"clusters": []}
    out = []
    for c in summary["clusters"]:
        if c["t"] != "I" or c["len"] < min_len or not (start <= c["ref"] < end):
            continue
        out.append({**c, "carriers": c["support"] + c.get("putative", 0)})
    return out


def _sv_reads(bam_paths, chrom, start, end, floor, *, bam_handle_getter, chrom_map, contig_links, include_duplicates, include_qcfail=False, reference=None):
    """((file, name, start, end, strand), {id, reference_start, reference_end[, sv]}) per primary
    alignment in ``[start, end)``, in file order. Never a read scope (Hide read, a panel's subset): these rows fill a
    shared tile cache."""
    token = _LENS_SCOPE.set(None)
    try:
        yield from _sv_reads_all(bam_paths, chrom, start, end, floor, bam_handle_getter=bam_handle_getter, chrom_map=chrom_map,
                                 contig_links=contig_links, include_duplicates=include_duplicates,
                                 include_qcfail=include_qcfail, reference=reference)
    finally:
        _LENS_SCOPE.reset(token)


def _sv_reads_all(bam_paths, chrom, start, end, floor, *, bam_handle_getter, chrom_map, contig_links, include_duplicates, include_qcfail=False, reference=None):
    from services.background_work import checkpoint
    index = {path: i for i, path in enumerate(bam_paths)}
    from services.sv_alleles import reference_session
    reference = reference_session(reference)  # one resolved FASTA handle for every record
    # Identical records (same file, name, extent, strand) are told apart by
    # their order: every fetch covering them sees them in the same order.
    import hashlib
    occurrences: dict = {}
    sha_occ_by_path: dict[str, dict[str, int]] = {}
    seen = 0
    for read, _chrom, path, _bam in _site_records(bam_paths, chrom, start, end, bam_handle_getter=bam_handle_getter,
                                                  chrom_map=chrom_map, contig_links=contig_links, include_duplicates=include_duplicates,
                                                  include_qcfail=include_qcfail):
        seen += 1
        if not seen & 255:
            checkpoint()  # the list's client went away
        if getattr(read, "is_duplicate", False) and not include_duplicates:
            continue
        if getattr(read, "is_qcfail", False) and not include_qcfail:
            continue
        from services.read_strand import record_strand
        ref_start, ref_end = int(read.reference_start), int(read.reference_end)
        serialize = getattr(read, "to_string", None)
        sha = hashlib.sha256(serialize().encode("utf-8")).hexdigest() if callable(serialize) else None
        sha_occ = 0
        if sha is not None:
            p_occ = sha_occ_by_path.setdefault(path, {})
            sha_occ = p_occ.get(sha, 0)
            p_occ[sha] = sha_occ + 1
        item = {"id": read.query_name, "reference_start": ref_start, "reference_end": ref_end,
                "_path": path, "_source_path": path, "_strand": None if read.is_supplementary else record_strand(read),
                **({"_sha": sha, "_occ": sha_occ} if sha is not None else {}),
                **alignment_evidence(read)}
        events = extract_sv_events(read, sv_extraction_floor(floor), reference=reference)
        if events:
            item["sv"] = events
        # Reads without events count too (the reference reads spanning a site).
        ident = (index[path], read.query_name, ref_start, ref_end, bool(read.is_reverse))
        occurrence = occurrences.get(ident, 0)
        occurrences[ident] = occurrence + 1
        yield ident + (occurrence,), item


# Smallest tile of the insertions-in-view cache; a tile is at least half the view.
CLUSTER_TILE_MIN = 8_192


def cluster_tile_size(span: int) -> int:
    size = CLUSTER_TILE_MIN
    while size * 2 < max(1, int(span)):
        size *= 2
    return size


def _tiled_sv_reads(bam_paths, chrom, start, end, floor, *, tile_cache, bam_handle_getter, chrom_map,
                    contig_links, include_duplicates, include_qcfail=False, reference=None) -> list[dict]:
    """``_sv_reads`` over ``[start, end)`` from cached tiles; missing tiles are read in
    contiguous runs (one fetch per run, each read's events extracted once)."""
    from services.signal_evidence import read_call_key, signal_filter_key
    size = cluster_tile_size(end - start)
    first, last = max(0, start) // size, max(0, end - 1) // size
    identity = ("v2", tuple((p, *_file_stamp(p)) for p in bam_paths), repr(chrom_map), repr(contig_links),
                chrom, size, int(floor), bool(include_duplicates), bool(include_qcfail), signal_filter_key(), _reference_key(reference),
                read_call_key())
    tiles: dict[int, list] = {}
    missing = []
    for t in range(first, last + 1):
        hit = tile_cache.get(identity + (t,), None)
        if hit is None:
            missing.append(t)
        else:
            tiles[t] = hit
    runs: list[list[int]] = []
    for t in missing:
        if runs and runs[-1][-1] == t - 1:
            runs[-1].append(t)
        else:
            runs.append([t])
    for run in runs:
        lo, hi = run[0] * size, (run[-1] + 1) * size
        fresh: dict[int, list] = {t: [] for t in run}
        for key, item in _sv_reads(bam_paths, chrom, lo, hi, floor, bam_handle_getter=bam_handle_getter,
                                   chrom_map=chrom_map, contig_links=contig_links,
                                   include_duplicates=include_duplicates, include_qcfail=include_qcfail, reference=reference):
            for t in run:
                if item["reference_end"] > t * size and item["reference_start"] < (t + 1) * size:
                    fresh[t].append((key, item))
        for t, rows in fresh.items():
            tile_cache.put(identity + (t,), rows)
            tiles[t] = rows
    # One row per alignment, in file order (file, start, then the fetch order of its first tile).
    merged: dict = {}
    for t in range(first, last + 1):
        for i, (key, item) in enumerate(tiles[t]):
            if key not in merged and item["reference_end"] > start and item["reference_start"] < end:
                merged[key] = ((key[0], key[2], t, i), item)
    return [item for _order, item in sorted(merged.values(), key=lambda row: row[0])]


_CLUSTER_TILES = None


def cluster_tile_cache():
    """The process's insertions-in-view tile cache (keyed by file identity)."""
    global _CLUSTER_TILES
    if _CLUSTER_TILES is None:
        from services.background_work import ResultCache
        _CLUSTER_TILES = ResultCache(max_entries=512, ttl_s=1800)
    return _CLUSTER_TILES


# ---------------------------------------------------------------------------
# Payload helpers for the router


def run_insert_report(bam_paths: list[str], chrom: str, ref: int, length: int) -> Optional[dict]:
    """What the run that called these BAMs reports for this insertion: fiberhmm-call's DAF
    insert-consensus pre-pass writes ``qc/<output BAM stem>.insert_consensus.json`` beside
    the BAM (its clusters, carriers and the share of confident consensus columns). Matched
    by contig, breakpoint (FiberHMM's 30 bp) and length (25%); None when there is none."""
    from services.cloud_placeholders import availability
    for bam_path in bam_paths:
        if "://" in str(bam_path):
            continue
        stem = os.path.splitext(os.path.basename(bam_path))[0]
        report_path = os.path.join(os.path.dirname(os.path.abspath(bam_path)), "qc", f"{stem}.insert_consensus.json")
        if not os.path.isfile(report_path) or availability(report_path) is not None:
            continue  # never an online-only placeholder (reading it would download it)
        try:
            with open(report_path) as handle:
                report = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(report, dict) or not str(report.get("schema", "")).startswith("fiberhmm.daf.insert_consensus"):
            continue
        tolerance = int(report.get("breakpoint_tolerance") or 30)
        matches = [e for e in report.get("insertions") or [] if isinstance(e, dict)
                   and e.get("contig") in (chrom, None) and isinstance(e.get("pos"), (int, float))
                   and abs(int(e["pos"]) - int(ref)) <= tolerance and e.get("length")
                   and abs(int(e["length"]) - int(length)) <= 0.25 * max(int(length), 1)]
        if not matches:
            continue
        best = max(matches, key=lambda e: (bool(e.get("used")), int(e.get("carriers") or 0)))
        return {"path": report_path, "used": bool(best.get("used")), "carriers": best.get("carriers"),
                "carriers_ct": best.get("carriers_ct"), "carriers_ga": best.get("carriers_ga"),
                "min_carriers": report.get("min_carriers"), "consensus_length": best.get("consensus_length"),
                "confident_fraction": best.get("confident_fraction")}
    return None


def _is_daf_dataset(dataset) -> bool:
    """A DddA/DddB DAF-seq dataset (its declared chemistry; else a deamination layer and no m6A)."""
    from services.chemistry_metadata import dataset_consensus_chemistry
    chemistry = dataset_consensus_chemistry(dataset) if dataset is not None else None
    if chemistry:
        return chemistry in ("ddda", "dddb")
    layers = getattr(dataset, "available_layers", None) or {}
    return bool(layers.get("deam")) and not layers.get("m6a")


def _dataset_bam_paths(state, dataset_id):
    from services.query_params import resolve_dataset_id

    dataset_id = resolve_dataset_id(state, dataset_id)
    dataset = state.get_dataset(dataset_id) if dataset_id else None
    if dataset is None:
        return None, None, "Dataset not found"
    from services.lift.capability import require
    require(dataset, "insertion_lens")
    if getattr(dataset, "data_type", None) != "bam":
        return dataset_id, None, "The insertion lens needs a BAM dataset (insertions live in the alignments)"
    paths = list(getattr(dataset, "paths", None) or [getattr(dataset, "path", None)])
    return dataset_id, [p for p in paths if p], None


def insertion_clusters_payload(state, *, chrom: str, start: int, end: int,
                               dataset_id: Optional[str] = None, min_len: int = DEFAULT_MIN_LEN,
                               tolerance: int = DEFAULT_TOLERANCE, conflict_options=None,
                               include_duplicates: bool = False, include_qcfail: bool = False,
                               view: Optional[tuple] = None, hidden_reads=None, read_ids=None, strand=None) -> dict:
    """The insertions listed in ``[start, end)`` from the reads the lens reads: the read track's duplicate / QC-fail
    toggles, panel cohort (``read_ids``/``hidden_reads``/``strand``), workspace quality filters judged on ``view``,
    and, with Spanning reads only, the molecules spanning ``view`` (Codex audit 63 G5 #14; 3.2.1 filter parity)."""
    from services.read_strand import normalize_strand
    from services.signal_evidence import request_spanning
    qwin = (int(view[0]), int(view[1])) if view is not None and int(view[1]) > int(view[0]) else None
    spanning = qwin if qwin is not None and request_spanning() else None
    norm_strand = normalize_strand(strand)
    token = _LENS_VIEW.set(spanning)
    try:
        return _insertion_clusters_payload(state, chrom=chrom, start=start, end=end, dataset_id=dataset_id,
                                           min_len=min_len, tolerance=tolerance, conflict_options=conflict_options,
                                           include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                           tiled=spanning is None, hidden_reads=hidden_reads, read_ids=read_ids,
                                           strand=norm_strand, quality_window=qwin)
    finally:
        _LENS_VIEW.reset(token)


def _insertion_clusters_payload(state, *, chrom: str, start: int, end: int, dataset_id, min_len, tolerance,
                                conflict_options, include_duplicates: bool, include_qcfail: bool, tiled: bool,
                                hidden_reads=None, read_ids=None, strand=None, quality_window=None) -> dict:
    chrom = state.translate_chrom(chrom)
    dataset_id, paths, error = _dataset_bam_paths(state, dataset_id)
    if error:
        return {"success": False, "error": error, "clusters": []}
    start = max(0, int(start))
    end = int(end)
    if end - start > MAX_CLUSTER_REGION:
        return {"success": False, "error": "Zoom in to 2 Mb or less to list insertions", "clusters": []}
    from services.analysis_query import quality_filter_surviving_read_ids
    from services.plasmid_reconcile import contig_links
    from services.variants_endpoint import _canonical_molecule_groups
    ds_obj = state.get_dataset(dataset_id) if callable(getattr(state, "get_dataset", None)) else None
    mg_snapshot = _canonical_molecule_groups(getattr(ds_obj, "molecule_groups", None))
    q0, q1 = quality_window or _LENS_VIEW.get() or (start, end)
    surviving = quality_filter_surviving_read_ids(
        state, dataset_id, chrom, q0, q1,
        include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        read_ids=read_ids, exclude_read_ids=hidden_reads, strand=strand,
        spanning=bool(_LENS_VIEW.get() is not None),
    )
    clusters = find_clusters(
        paths, chrom, start, end, min_len=max(1, int(min_len)), tolerance=max(0, int(tolerance)),
        chrom_map=getattr(state, "chrom_map", None),
        contig_links=contig_links(state, path=paths[0]) if paths else None,
        # (tiles hold every molecule: a Spanning view reads its own, G5 #14)
        tile_cache=cluster_tile_cache() if tiled else None,
        reference=getattr(state, 'fasta', None), conflict_options=conflict_options,
        include_duplicates=include_duplicates, include_qcfail=include_qcfail, hidden_reads=hidden_reads,
        molecule_groups=mg_snapshot or None, dataset_id=dataset_id,
        read_ids=read_ids, strand=strand, surviving_ids=surviving,
    )
    return {"success": True, "dataset_id": dataset_id, "chrom": chrom, "clusters": clusters}


def insertion_lens_payload(state, *, chrom: str, pos: int, dataset_id: Optional[str] = None,
                           tolerance: int = DEFAULT_TOLERANCE, len_min: int = DEFAULT_MIN_LEN,
                           len_max: Optional[int] = None, ref: Optional[int] = None,
                           length: Optional[int] = None, include_duplicates: bool = False, include_qcfail: bool = False,
                           flank: int = DEFAULT_FLANK,
                           max_carriers: int = DEFAULT_MAX_CARRIERS,
                           max_reference: int = DEFAULT_MAX_REFERENCE,
                           consensus: bool = True, include_sequences: bool = False,
                           ml_threshold: int = 125, layer_names: Optional[list[str]] = None,
                           include_methylation: bool = True, hide_terminal_gaps: bool = True, conflict_options=None,
                           view: Optional[tuple] = None, hidden_reads=None, read_ids=None, strand=None,
                           quality_window: Optional[tuple] = None) -> dict:
    """``view``: the panel's view (start, end); with Spanning reads only, the lens reads the molecules spanning it,
    and workspace quality-filter read survival is judged on it even with Spanning off. ``read_ids`` / ``hidden_reads``
    / ``strand``: the panel's displayed read subset, hidden reads, and DAF strand."""
    from services.read_strand import normalize_strand
    norm_strand = normalize_strand(strand)
    if hidden_reads or read_ids is not None:
        current = _LENS_SCOPE.get()
        cur_inc, cur_exc = current if current is not None else (None, frozenset())
        if read_ids is not None:
            req_inc = frozenset(map(str, read_ids))
            next_inc = req_inc if cur_inc is None else (cur_inc & req_inc)
        else:
            next_inc = cur_inc
        next_exc = set(cur_exc) | {str(x) for x in (hidden_reads or ()) if x}
        with lens_read_scope(next_inc, next_exc):
            return insertion_lens_payload(state, chrom=chrom, pos=pos, dataset_id=dataset_id, tolerance=tolerance,
                                          len_min=len_min, len_max=len_max, ref=ref, length=length,
                                          include_duplicates=include_duplicates, include_qcfail=include_qcfail, flank=flank,
                                          max_carriers=max_carriers, max_reference=max_reference, consensus=consensus,
                                          include_sequences=include_sequences, ml_threshold=ml_threshold,
                                          layer_names=layer_names, include_methylation=include_methylation,
                                          hide_terminal_gaps=hide_terminal_gaps, conflict_options=conflict_options,
                                          view=view, strand=norm_strand, quality_window=quality_window)
    from services.signal_evidence import request_spanning
    qwin = quality_window or ((int(view[0]), int(view[1])) if view is not None and int(view[1]) > int(view[0]) else None)
    token = _LENS_VIEW.set((int(view[0]), int(view[1])) if view is not None and int(view[1]) > int(view[0]) and request_spanning() else _LENS_VIEW.get())
    try:
        return _insertion_lens_payload(state, chrom=chrom, pos=pos, dataset_id=dataset_id, tolerance=tolerance,
                                       len_min=len_min, len_max=len_max, ref=ref, length=length,
                                       include_duplicates=include_duplicates, include_qcfail=include_qcfail, flank=flank,
                                       max_carriers=max_carriers, max_reference=max_reference, consensus=consensus,
                                       include_sequences=include_sequences, ml_threshold=ml_threshold,
                                       layer_names=layer_names, include_methylation=include_methylation,
                                       hide_terminal_gaps=hide_terminal_gaps, conflict_options=conflict_options,
                                       quality_window=qwin, strand=norm_strand)
    finally:
        _LENS_VIEW.reset(token)


def _insertion_lens_payload(state, *, chrom, pos, dataset_id, tolerance, len_min, len_max, ref, length,
                            include_duplicates, include_qcfail, flank, max_carriers, max_reference, consensus,
                            include_sequences, ml_threshold, layer_names, include_methylation, hide_terminal_gaps,
                            conflict_options, quality_window=None, strand=None) -> dict:
    from services.analysis_query import quality_filter_surviving_read_ids
    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.read_policy import workspace_read_settings_key
    from services.read_quality_filters import active_quality_filters
    from services.signal_evidence import read_call_key, request_min_fp_quality, signal_filter_key
    from services.plasmid_reconcile import contig_links

    chrom = state.translate_chrom(chrom)
    dataset_id, paths, error = _dataset_bam_paths(state, dataset_id)
    if error:
        return {"success": False, "error": error}
    loader_kwargs = {
        "include_methylation": bool(include_methylation),
        "ml_threshold": int(ml_threshold),
        "include_layers": True,
        "requested_layers": layer_names,
        "include_layer_qualities": True,
        "hide_terminal_gaps": bool(hide_terminal_gaps),
        "infer_legacy_layers": bool(getattr(state, "infer_legacy_layers", True)),
        "legacy_nuc_min_size": int(getattr(state, "legacy_nuc_min_size", 90)),
        "min_fp_quality": request_min_fp_quality(),
        "short_terminal_footprint_bp": short_terminal_footprint_bp_for(state),
    }
    from services.variants_endpoint import _canonical_molecule_groups
    qfilters = active_quality_filters(state)
    ws_key = workspace_read_settings_key(state)
    ds_obj = state.get_dataset(dataset_id)
    daf = _is_daf_dataset(ds_obj)
    mg_snapshot = _canonical_molecule_groups(getattr(ds_obj, "molecule_groups", None))
    stamps = tuple((p, *_file_stamp(p)) for p in paths)
    chrom_map = getattr(state, "chrom_map", None)
    links = contig_links(state, path=paths[0]) if paths else None
    # Remote files have no local stamp to notice a new version by: not cached.
    cacheable = all(stamp[1] is not None for stamp in stamps)
    key = (
        "reconstruction:v1", "native-banded-wavefront:v1", dataset_id, stamps, repr(chrom_map), repr(links),
        chrom, int(pos), int(tolerance), int(len_min),
        len_max, ref, length, bool(include_duplicates), bool(include_qcfail), int(flank), int(max_carriers), int(max_reference), bool(consensus),
        bool(include_sequences), repr(sorted(loader_kwargs.items())), daf, signal_filter_key(state), read_call_key(),
        ws_key, quality_window, strand,
        _reference_key(getattr(state, 'fasta', None)),
        repr(sorted(normalize_conflict_options(conflict_options).items())),
        # (the read scope a Compare request reads under, and the Spanning view: G3 #13, M2 #7)
        _scope_key(),
        mg_snapshot,
    )
    with _cache_lock:
        cached = _cache.get(key) if cacheable else None
        if cached is not None:
            _cache.move_to_end(key)
            return cached
    scope = _LENS_SCOPE.get()
    anchor = int(ref if ref is not None else pos)
    q0, q1 = quality_window or _LENS_VIEW.get() or (max(0, anchor - int(flank)), anchor + int(flank) + 1)
    surviving = quality_filter_surviving_read_ids(
        state, dataset_id, chrom, q0, q1,
        include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        read_ids=scope[0] if scope is not None else None,
        exclude_read_ids=scope[1] if scope is not None else None,
        strand=strand,
        spanning=bool(_LENS_VIEW.get() is not None),
    )
    payload = _build_lens_payload(paths, chrom, pos, tolerance, len_min, len_max, flank, ref, length, include_duplicates,
                                  include_qcfail, max_carriers, max_reference, consensus, include_sequences,
                                  loader_kwargs, chrom_map, links, daf, state, conflict_options,
                                  mg_snapshot=mg_snapshot, dataset_id=dataset_id,
                                  quality_filters=qfilters, surviving_ids=surviving, strand=strand)
    payload["dataset_id"] = dataset_id
    if not cacheable or not payload.get("success") or payload.get("consensus_resource"):
        return payload
    with _cache_lock:
        _cache[key] = payload
    return payload


def _build_lens_payload(paths, chrom, pos, tolerance, len_min, len_max, flank, ref, length, include_duplicates,
                        include_qcfail, max_carriers, max_reference, consensus, include_sequences, loader_kwargs,
                        chrom_map, links, daf, state, conflict_options, *, mg_snapshot=None, dataset_id=None,
                        quality_filters=None, surviving_ids=None, strand=None):
    return build_lens(
        paths, chrom, pos=int(pos), tolerance=max(0, int(tolerance)), len_min=max(1, int(len_min)),
        len_max=int(len_max) if len_max is not None else None, flank=int(flank),
        ref=int(ref) if ref is not None else None, length=int(length) if length is not None else None,
        include_duplicates=bool(include_duplicates), include_qcfail=bool(include_qcfail),
        max_carriers=max(1, int(max_carriers)), max_reference=max(0, int(max_reference)),
        consensus=consensus, include_sequences=include_sequences, loader_kwargs=loader_kwargs,
        chrom_map=chrom_map,
        contig_links=links,
        daf=daf,
        reference=getattr(state, 'fasta', None), conflict_options=conflict_options,
        molecule_groups=mg_snapshot or None, dataset_id=dataset_id,
        quality_filters=quality_filters, surviving_ids=surviving_ids, strand=strand,
    )
