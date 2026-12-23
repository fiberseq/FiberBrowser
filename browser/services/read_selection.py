"""Shared read selection helpers for display and analysis request scopes."""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from services.read_columns import IntColumn


def base_read_id(read_id: str) -> str:
    """Strip numeric segment suffixes used by split/linked read views."""
    head, sep, tail = read_id.rpartition("_")
    if sep and tail.isdigit():
        return head
    return read_id


def read_id_keys(read):
    """Display identity and cohort identity; never infer molecule sharing from QNAME."""
    if isinstance(read, Mapping):
        keys = {str(v) for v in (read.get("id"), read.get("analysis_id")) if v is not None}
        # Its record key (DESIGN_GRAPH_PRIMARY §3.1): an id set written in another view (a graph row's record)
        # names the record, never the row index or placement.
        if read.get("analysis_id") is not None:
            from services.lift.cohort import record_key
            rk = record_key(read["analysis_id"])
            if rk:
                keys.add(rk)
        # A display row folded from several records (supplementary_display='fold')
        # answers to each member's cohort identity.
        folded = (read.get("live_lift") or {}).get("folded") if isinstance(read.get("live_lift"), Mapping) else None
        if folded:
            from services.lift.cohort import record_key
            for v in folded.get("analysis_ids") or ():
                if v is not None:
                    keys.add(str(v))
                    rk = record_key(v)
                    if rk:
                        keys.add(rk)
        return keys
    from services.lift.cohort import record_key
    rk = record_key(read) if read is not None else None
    return {str(read), rk} if rk and rk != str(read) else {str(read)}


def _graph_identity_record_key(value):
    """The record key of a graph row's cohort identity (its placement is "primary", which linear rows never carry:
    they name their chain), else None. A graph row stands for its record in every view (DESIGN_GRAPH_PRIMARY §3.1)."""
    if not isinstance(value, str) or not value.startswith("lift-cohort:v1 ") or '"primary"]' not in value[-12:]:
        return None
    from services.lift.cohort import record_key
    return record_key(value)


def with_graph_record_keys(ids):
    """A requested id set that also names the records of graph rows' identities (graph features): a graph band's
    shown reads (Read Stats, a sort's preview scope) are graph identities, which match linear and analysis rows of
    the same record by record key. Linear identities stay exact (split rows of one record stay apart)."""
    if ids is None:
        return None
    out = set(ids)
    for value in list(out):
        rk = _graph_identity_record_key(value)
        if rk:
            out.add(rk)
    return out


def cohort_read_id(read):
    return read.get("analysis_id") or read.get("id", "")


def read_matches_id_filter(read_id, filter_ids: set[str]) -> bool:
    """Match either exact read IDs or base IDs with numeric segment suffixes."""
    return any(key in filter_ids or base_read_id(key) in filter_ids for key in read_id_keys(read_id))


_QUAL_OR_LIFT_PREFIXES = ("alignment-record:", "lift-cohort:v1 ", "lift-record:v1 ")


def ordinary_filter_aliases(filter_ids: Iterable[str]) -> set[str]:
    """Single-level stripped base aliases for ordinary (non-qualified) filter IDs."""
    return {
        base_read_id(str(fid)) for fid in filter_ids
        if not str(fid).startswith(_QUAL_OR_LIFT_PREFIXES)
    }


def read_matches_ordinary_filter(read_id, filter_ids: set[str], raw_aliases: set[str] | None = None) -> bool:
    """Single-level symmetric numeric-suffix alias match for ordinary (non-exact) read filters:
    matches exact identity, base_read_id(row_key) in filter_ids (r -> r_1), or row_key in raw_aliases
    (r_1 -> r, r_1_2 -> r_1) without chaining suffixes or cross-matching siblings (Round 29 M5 / Round 34 H5)."""
    aliases = ordinary_filter_aliases(filter_ids) if raw_aliases is None else raw_aliases
    for key in read_id_keys(read_id):
        if key in filter_ids:
            return True
        if not key.startswith(_QUAL_OR_LIFT_PREFIXES) and (key in aliases or base_read_id(key) in filter_ids):
            return True
    return False


def compile_filter_groups(groups: Iterable[Iterable[str]]) -> tuple[tuple[frozenset[str], frozenset[str]], ...]:
    """Precompile conjunctive filter groups once per request into (group_set, ordinary_aliases) pairs
    so per-read matching is O(groups) without quadratic alias reconstruction (Round 34 H5 & M9),
    expanding graph-primary identities to their record keys for cross-view matching (Round 37 H10)."""
    compiled = []
    for g in groups:
        if g is None:
            continue
        g_set = frozenset(with_graph_record_keys(str(x) for x in g if x))
        compiled.append((g_set, frozenset(ordinary_filter_aliases(g_set))))
    return tuple(compiled)


def read_matches_compiled_groups(
    read_id,
    compiled_groups: Sequence[tuple[frozenset[str], frozenset[str]]],
) -> bool:
    """Match a read against every precompiled conjunctive filter group using single-level
    non-sibling ordinary matching (Round 34 H5 & M9)."""
    if not compiled_groups:
        return True
    keys = read_id_keys(read_id)
    for g_set, g_aliases in compiled_groups:
        if not g_set:
            return False
        matched = False
        for key in keys:
            if key in g_set or (
                not key.startswith(_QUAL_OR_LIFT_PREFIXES)
                and (key in g_aliases or base_read_id(key) in g_set)
            ):
                matched = True
                break
        if not matched:
            return False
    return True


def filter_reads_by_ordinary_id_set(reads: Sequence[Mapping[str, Any]], filter_ids: set[str]) -> list[dict]:
    aliases = ordinary_filter_aliases(filter_ids)
    return [
        dict(read)
        for read in reads
        if read_matches_ordinary_filter(read, filter_ids, aliases)
    ]


_MAX_SCOPE_NESTING_DEPTH = 8


def validate_scope_dict(raw: Any, *, depth: int = 0) -> dict[str, Any]:
    """Validate a structured read-scope predicate (``read_ids``, ``exact_read_ids``,
    ``filter_groups``, ``exclude_read_ids``, recursive ``union_scopes``) so malformed
    or unsupported scope shapes are rejected explicitly rather than silently widened."""
    if not isinstance(raw, Mapping):
        raise ValueError("scope must be an object")
    if depth > _MAX_SCOPE_NESTING_DEPTH:
        raise ValueError("scope nesting exceeds maximum depth")
    allowed_keys = {"read_ids", "exact_read_ids", "filter_groups", "exclude_read_ids", "union_scopes"}
    unknown = set(raw.keys()) - allowed_keys
    if unknown:
        raise ValueError(f"unsupported scope keys: {sorted(unknown)}")
    read_ids = raw.get("read_ids")
    if read_ids is not None:
        if not isinstance(read_ids, list) or not all(isinstance(x, str) for x in read_ids):
            raise ValueError("read_ids must list ids")
        read_ids = list(read_ids)
    exact_raw = raw.get("exact_read_ids", False)
    if not isinstance(exact_raw, bool):
        raise ValueError("exact_read_ids must be a boolean")
    filter_groups = raw.get("filter_groups")
    if filter_groups is not None:
        if not isinstance(filter_groups, list) or not all(
            isinstance(g, list) and all(isinstance(x, str) for x in g) for g in filter_groups
        ):
            raise ValueError("filter_groups must list id lists")
        filter_groups = [list(g) for g in filter_groups]
    exclude_read_ids = raw.get("exclude_read_ids")
    if exclude_read_ids is not None:
        if not isinstance(exclude_read_ids, list) or not all(isinstance(x, str) for x in exclude_read_ids):
            raise ValueError("exclude_read_ids must list ids")
        exclude_read_ids = list(exclude_read_ids)
    union_scopes = raw.get("union_scopes")
    if union_scopes is not None:
        if not isinstance(union_scopes, list) or not union_scopes:
            raise ValueError("union_scopes must be a non-empty list of scope objects")
        union_scopes = [validate_scope_dict(sub, depth=depth + 1) for sub in union_scopes]
    return {
        "read_ids": read_ids,
        "exact_read_ids": exact_raw,
        "filter_groups": filter_groups,
        "exclude_read_ids": exclude_read_ids,
        "union_scopes": union_scopes,
    }


def compile_scope_predicate(scope: Mapping[str, Any]) -> dict[str, Any]:
    """Compile a validated read-scope predicate once per request for O(1)/O(groups)
    row matching across clustering, graph analysis, non-carrier helpers, and annotations.
    Preserves ALL top-level restrictions conjunctively even when ``union_scopes`` is also
    present so sibling positive predicates are never silently discarded (Round 36 H3)."""
    exclude_raw = scope.get("exclude_read_ids")
    exclude_set = set(with_graph_record_keys(exclude_raw)) if exclude_raw else None
    union_raw = scope.get("union_scopes")
    union_branches = tuple(compile_scope_predicate(sub) for sub in union_raw) if union_raw else None
    fg_raw = scope.get("filter_groups")
    compiled_groups = compile_filter_groups(fg_raw) if fg_raw is not None else None
    rids_raw = scope.get("read_ids")
    exact = bool(scope.get("exact_read_ids", False))
    read_set = None
    read_aliases = None
    if rids_raw is not None:
        read_set = frozenset(with_graph_record_keys(rids_raw))
        if not exact:
            read_aliases = frozenset(ordinary_filter_aliases(read_set))
    return {
        "exclude": exclude_set,
        "union_branches": union_branches,
        "groups": compiled_groups,
        "exact": exact,
        "read_ids": read_set,
        "read_aliases": read_aliases,
    }


def read_matches_compiled_scope(read, compiled: Mapping[str, Any]) -> bool:
    """Evaluate a precompiled scope predicate against a read dict or read ID."""
    exclude = compiled.get("exclude")
    if exclude and read_matches_id_filter(read, exclude):
        return False
    branches = compiled.get("union_branches")
    if branches is not None and not any(read_matches_compiled_scope(read, b) for b in branches):
        return False
    groups = compiled.get("groups")
    if groups is not None and not read_matches_compiled_groups(read, groups):
        return False
    read_ids = compiled.get("read_ids")
    if read_ids is not None:
        if not read_ids:
            return False
        if compiled.get("exact"):
            return bool(read_id_keys(read) & read_ids)
        return read_matches_ordinary_filter(read, read_ids, compiled.get("read_aliases"))
    return True


def filter_reads_by_id_set(reads: Sequence[Mapping[str, Any]], filter_ids: set[str]) -> list[dict]:
    return [
        dict(read)
        for read in reads
        if read_matches_id_filter(read, filter_ids)
    ]


def is_read_spanning(read: Mapping[str, Any], region_width: int) -> bool:
    if read.get("live_lift"):
        from services.lift.reads import body_spans_view
        return body_spans_view(read["live_lift"], 0, region_width)
    intervals = read.get("intervals") or []
    return bool(intervals and intervals[0][0] <= 0 and intervals[-1][1] >= region_width)


def count_footprints(read: Mapping[str, Any]) -> int:
    ll = read.get("live_lift")
    if not ll:
        return sum(1 for interval in read.get("intervals", []) if interval[2] > 0)
    if ll.get("footprints") is not None:
        # A lifted row: its source record's whole count (the native loader's rule, never the crop's; audit 63 B-3).
        return int(ll["footprints"])
    calls = ll.get("calls", {}).get("intervals", [])
    return len({(ll.get("record"), calls[i] if i < len(calls) and calls[i] is not None else ("interval", i))
                for i, iv in enumerate(read.get("intervals", [])) if iv[2] > 0})


def filter_reads_by_min_footprints(
    reads: Sequence[Mapping[str, Any]],
    min_footprints: int,
    *,
    has_footprint_layer: bool,
) -> list[dict]:
    if min_footprints <= 0 or not has_footprint_layer:
        return [dict(read) for read in reads]
    return [
        dict(read)
        for read in reads
        if count_footprints(read) >= min_footprints
    ]


def filter_reads_by_cluster_focus(
    reads: Sequence[Mapping[str, Any]],
    cluster_assignments: Mapping[str, int],
    focus_clusters: set[int] | None,
) -> list[dict]:
    if not focus_clusters:
        return [dict(read) for read in reads]
    return [
        dict(read)
        for read in reads
        if cluster_assignments.get(cohort_read_id(read)) in focus_clusters
    ]


def read_body_spans(read):
    """Continuous target body; connectors and off-target payloads are holes."""
    ll = read.get("live_lift")
    if ll:
        from services.lift.reads import _body_spans, _merge
        return _merge(_body_spans(ll))
    body_span = read.get("body_span")
    if isinstance(body_span, (list, tuple)) and len(body_span) == 2 and body_span[1] > body_span[0]:
        return [[int(body_span[0]), int(body_span[1])]]
    intervals = read.get("intervals")
    if not intervals:
        return []
    if type(intervals) is IntColumn and intervals.width is not None and intervals.width >= 2:
        arr = intervals.array
        return [[int(arr[0, 0]), int(arr[-1, 1])]]
    first, last = intervals[0], intervals[-1]
    if len(first) < 2 or len(last) < 2:
        return []
    return [[first[0], last[1]]]


def body_overlap(read, start, end):
    return sum(max(0, min(end, b) - max(start, a)) for a, b in read_body_spans(read))
