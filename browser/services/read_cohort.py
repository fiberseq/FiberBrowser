"""The displayed read cohort a request carries, one predicate for every Variants and graph engine (Codex audit 63
G5 #1/#2/#3/#7/#8): ``read_ids`` (a panel's subset: only these; [] none; None every read) and ``hidden_reads`` /
``hidden_read_ids`` (Hide read: never these).

A read is matched by any of its identities, the read side expanded and the listed names taken literally: its id, its
read name (QNAME), its lifted QNAME, its analysis id and the canonical record key of each. So a listed QNAME names
every record of that read, and a listed record key (``lift-record:v1 [...]``) or analysis id names that record only
(two molecules sharing a QNAME stay two).
"""
from __future__ import annotations

from typing import Iterable, Optional


def read_identities(*names) -> frozenset:
    """Every identity of one read from what a row knows of it (its id, QNAME, analysis id, ...): each name, its record
    key and the QNAME inside a lifted key."""
    from services.lift.cohort import record_key
    from services.window_quant_selection import _qname_of
    out = set()
    for n in names:
        if n is None or n == "":
            continue
        s = str(n)
        out.add(s)
        rk = record_key(s)
        if rk:
            out.add(str(rk))
        q = _qname_of(s)
        if q:
            out.add(str(q))
    return frozenset(out)


def row_identities(row: dict) -> frozenset:
    """A read row's identities (a working-set row, a graph row, a lifted inspection row)."""
    lift = row.get("live_lift") if isinstance(row.get("live_lift"), dict) else {}
    return read_identities(row.get("id"), row.get("read"), row.get("qname"), row.get("analysis_id"), row.get("record_key"),
                           row.get("row_id"), lift.get("qname"))


class Cohort:
    """One dataset's displayed reads: ``include`` (None: every read) and ``exclude``."""

    __slots__ = ("include", "exclude")

    def __init__(self, include: Optional[Iterable[str]] = None, exclude: Optional[Iterable[str]] = None):
        self.include = frozenset(map(str, include)) if include is not None else None
        self.exclude = frozenset(map(str, exclude or ()))

    @property
    def everything(self) -> bool:
        return self.include is None and not self.exclude

    def keeps_ids(self, ids: frozenset) -> bool:
        if self.exclude and ids & self.exclude:
            return False
        return self.include is None or bool(ids & self.include)

    def keeps(self, *names) -> bool:
        return self.everything or self.keeps_ids(read_identities(*names))

    def keeps_row(self, row: dict) -> bool:
        return self.everything or self.keeps_ids(row_identities(row))

    def key(self):
        """For cache keys: None when every read is kept."""
        if self.everything:
            return None
        import hashlib
        import json
        return hashlib.sha1(json.dumps([None if self.include is None else sorted(self.include), sorted(self.exclude)])
                            .encode()).hexdigest()


EVERY_READ = Cohort()


def _names(v, what: str):
    if v is None:
        return None
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(f"{what} must list read names")
    return v


def cohort_of(body: dict, dataset_id: str) -> Cohort:
    """The cohort of ``dataset_id`` in a request body: per-dataset maps (``read_ids`` / ``hidden_reads`` as
    {dataset: [names]}) or one dataset's lists (``read_ids`` / ``hidden_read_ids`` as [names]). Raises ValueError on a
    malformed value."""
    inc = body.get("read_ids")
    if isinstance(inc, dict):
        inc = _names(inc.get(dataset_id), "read_ids")
    else:
        inc = _names(inc, "read_ids")
    exc = body.get("hidden_read_ids")
    exc = _names(exc, "hidden_read_ids")
    hidden = body.get("hidden_reads")
    if hidden is not None:
        if not isinstance(hidden, dict):
            raise ValueError("hidden_reads must map datasets to read names")
        more = _names(hidden.get(dataset_id), "hidden_reads")
        exc = list(exc or []) + list(more or [])
    return Cohort(inc, exc)


class CohortMap:
    """Cohorts per dataset (``per``), else ``default`` for any other dataset."""

    __slots__ = ("default", "per")

    def __init__(self, default: Optional[Cohort] = None, per: Optional[dict] = None):
        self.default = default if default is not None and not default.everything else None
        self.per = {str(k): c for k, c in (per or {}).items() if c is not None and not c.everything}

    @property
    def everything(self) -> bool:
        return self.default is None and not self.per

    def for_dataset(self, dataset_id) -> Optional[Cohort]:
        return self.per.get(str(dataset_id), self.default)

    def key(self):
        if self.everything:
            return None
        return (self.default.key() if self.default else None, tuple(sorted((k, c.key()) for k, c in self.per.items())))


def cohort_map_of(body: dict) -> CohortMap:
    """A request's cohorts: one dataset's lists (``read_ids`` / ``hidden_read_ids`` as [names]: the default) and
    per-dataset maps (``read_ids`` / ``hidden_reads`` as {dataset: [names]})."""
    inc, exc, hidden = body.get("read_ids"), body.get("hidden_read_ids"), body.get("hidden_reads")
    default = Cohort(_names(inc, "read_ids") if not isinstance(inc, dict) else None, _names(exc, "hidden_read_ids"))
    if hidden is not None and not isinstance(hidden, dict):
        raise ValueError("hidden_reads must map datasets to read names")
    named = set(inc if isinstance(inc, dict) else ()) | set(hidden or ())
    per = {}
    for ds in named:
        c = cohort_of({"read_ids": inc if isinstance(inc, dict) else None, "hidden_reads": hidden}, ds)
        if not isinstance(inc, dict) and default.include is not None:
            c = Cohort(default.include, c.exclude)
        per[ds] = Cohort(c.include, set(c.exclude) | set(default.exclude))
    return CohortMap(default, per)
