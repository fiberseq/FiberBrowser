"""Shared analysis read-query normalization.

This module intentionally keeps algorithms out of routers. It only normalizes
the common "which reads should this analysis see?" contract used by clustering,
peak scanning, footprint analysis, co-accessibility, read stats, and notebook
helpers.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import threading
from typing import Iterable, Mapping, Optional, Sequence

from models.domain import WorkingSet
from services.query_params import resolve_dataset_id, resolve_dataset_ids
from services.read_metrics import DEFAULT_SAMPLE_SEED, normalize_sample_seed, sample_stable_by_id
from services.working_sets import normalize_requested_layers


def _normalize_read_id_map(state, values: Optional[Mapping[str, Sequence[str]]]) -> dict[str, list[str]]:
    if not values:
        return {}
    out: dict[str, list[str]] = {}
    for raw_dataset_id, ids in values.items():
        resolved = resolve_dataset_id(state, raw_dataset_id)
        if not resolved:
            continue
        cleaned = [str(read_id) for read_id in (ids or []) if str(read_id)]
        out[resolved] = cleaned
    return out


def _resolve_explicit(value):
    from services.signal_evidence import parse_hide_uncalled
    return parse_hide_uncalled(getattr(value, "default", value))


def _request_spanning() -> bool:
    from services.signal_evidence import request_spanning
    return request_spanning()


def _resolve_hide_uncalled(value) -> bool:
    """An explicit setting, else the request's ``hide_uncalled`` (default: hide)."""
    from services.signal_evidence import parse_hide_uncalled, request_hide_uncalled
    parsed = parse_hide_uncalled(getattr(value, "default", value))
    return request_hide_uncalled() if parsed is None else parsed


@dataclass(frozen=True)
class AnalysisReadQuery:
    chrom: str
    start: int
    end: int
    dataset_ids: list[str]
    purpose: str = "analysis"
    spanning: bool = False
    sample_seed: str = DEFAULT_SAMPLE_SEED
    read_ids_by_dataset: dict[str, list[str]] = field(default_factory=dict)
    # Active server-side notebook filters kept separate from requested read_ids so
    # both restrictions are evaluated independently against full row identities (Round 34 M4/M5).
    notebook_filter_by_dataset: dict[str, list[str]] = field(default_factory=dict)
    # None: no read scope. An explicit empty list scopes to no reads at all.
    singleton_read_ids: Optional[list[str]] = None
    max_reads: Optional[int] = None
    min_footprints: int = 0
    # Reads without footprint calls: hidden at every min_footprints unless False
    # (Min footprints' "All reads, including uncalled", the frontend's -1).
    hide_uncalled: bool = True
    include_methylation: bool = True
    include_layers: bool = True
    requested_layers: tuple[str, ...] = ()
    include_layer_qualities: bool = True
    infer_legacy_layers: bool = True
    legacy_nuc_min_size: int = 90
    # DAF-seq panels showing one strand: dataset id -> 'CT' / 'GA'.
    strand_by_dataset: dict[str, str] = field(default_factory=dict)
    lift_hap_by_dataset: dict[str, str] = field(default_factory=dict)
    # Reads the user hid in a panel (its context menu's Hide read): dataset id -> read ids no analysis uses.
    exclude_read_ids_by_dataset: dict[str, tuple] = field(default_factory=dict)
    cohort_descriptions: dict[str, dict] = field(default_factory=dict, compare=False)

    @classmethod
    def from_request(
        cls,
        state,
        *,
        chrom: str,
        start: int,
        end: int,
        spanning: Optional[bool] = None,
        dataset_id: Optional[str] = None,
        dataset_ids: Optional[Iterable[str] | str] = None,
        sample_seed: Optional[str] = None,
        read_ids: Optional[Sequence[str]] = None,
        read_ids_by_dataset: Optional[Mapping[str, Sequence[str]]] = None,
        max_reads: Optional[int] = None,
        min_footprints: Optional[int] = None,
        hide_uncalled: Optional[bool] = None,
        include_methylation: bool = True,
        include_layers: bool = True,
        requested_layers: Optional[Iterable[str] | str] = None,
        include_layer_qualities: bool = True,
        infer_legacy_layers: Optional[bool] = None,
        legacy_nuc_min_size: Optional[int] = None,
        strand_by_dataset: Optional[Mapping[str, str]] = None,
        capability: str = "analysis",
        lift_hap_by_dataset: Optional[Mapping[str, str]] = None,
        exclude_read_ids_by_dataset: Optional[Mapping[str, Sequence[str]]] = None,
        notebook_scope: bool = False,
        notebook_filters_override: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> "AnalysisReadQuery":
        resolved_dataset_ids = resolve_dataset_ids(state, dataset_ids=dataset_ids, dataset_id=dataset_id)
        # Min footprints: the caller's, else the request's (services/signal_evidence.request_min_footprints:
        # the browser's value, default 5), so an analysis sees the reads the read track shows.
        explicit_min = getattr(min_footprints, "default", min_footprints)
        if explicit_min is None:
            from services.signal_evidence import request_min_footprints
            min_footprints = request_min_footprints()
        elif int(explicit_min or 0) < 0:
            # Min footprints' "All reads, including uncalled" choice (the frontend's -1).
            min_footprints = 0
            if _resolve_explicit(hide_uncalled) is None:
                hide_uncalled = False
        # Unsupported capabilities refuse explicit lifted scopes and leave
        # lifted datasets out of implicit all-dataset scopes (default-deny).
        from services.lift.capability import SUPPORTED, is_lifted, require_for_ids
        normalized_read_ids = _normalize_read_id_map(state, read_ids_by_dataset)
        if read_ids_by_dataset:
            # Selected ids name datasets even when the all-datasets scope
            # omits lifted panels; never reinterpret their rows as BigBed.
            require_for_ids(state, normalized_read_ids.keys(), capability)
        if capability not in SUPPORTED:
            if dataset_ids is None and dataset_id is None:
                datasets = getattr(state, "datasets", {}) or {}
                resolved_dataset_ids = [d for d in resolved_dataset_ids if not is_lifted(datasets.get(d))]
            else:
                require_for_ids(state, resolved_dataset_ids, capability)
        from services.read_strand import normalize_strand
        strands = {str(k): s for k, v in (strand_by_dataset or {}).items() if (s := normalize_strand(v))}
        if strands:
            include_methylation = True  # strands come from deamination marks
        excluded_sets: dict[str, set[str]] = {}
        for raw_k, raw_v in (exclude_read_ids_by_dataset or {}).items():
            if not raw_v:
                continue
            resolved_k = resolve_dataset_id(state, str(raw_k)) or str(raw_k)
            excluded_sets.setdefault(resolved_k, set()).update(str(r) for r in raw_v)
        excluded = {k: tuple(sorted(v)) for k, v in excluded_sets.items() if v}
        notebook_filters: dict[str, list[str]] = {}
        if notebook_scope:
            # A notebook's read filter (set_read_filter) limits what each dataset's panels show:
            # keep it as an independent restriction alongside any requested read_ids rather than
            # pre-intersecting literal strings before BAM evaluation (Codex round 3 #15 / Round 34 M4).
            # When an endpoint captured an atomic snapshot under state_lock alongside its publish
            # token (Round 37 H1), score against that exact snapshot to prevent ABA races.
            raw_nb = notebook_filters_override if notebook_filters_override is not None else notebook_read_filters()
            for ds in resolved_dataset_ids:
                if ds in raw_nb:
                    notebook_filters[ds] = list(raw_nb[ds])
        return cls(
            chrom=state.translate_chrom(chrom),
            start=int(start),
            end=int(end),
            dataset_ids=resolved_dataset_ids,
            # Spanning reads only: the caller's, else the request's (the read track's toggle; default off).
            spanning=bool(spanning) if getattr(spanning, "default", spanning) is not None else _request_spanning(),
            purpose="display" if capability in ("compact_reads", "compact_all") else "analysis",
            sample_seed=normalize_sample_seed(sample_seed),
            read_ids_by_dataset=normalized_read_ids,
            notebook_filter_by_dataset=notebook_filters,
            singleton_read_ids=(
                None if read_ids is None else [str(read_id) for read_id in read_ids if str(read_id)]
            ),
            max_reads=int(max_reads) if max_reads and int(max_reads) > 0 else None,
            min_footprints=max(0, int(min_footprints or 0)),
            hide_uncalled=_resolve_hide_uncalled(hide_uncalled),
            include_methylation=bool(include_methylation),
            include_layers=bool(include_layers),
            requested_layers=normalize_requested_layers(requested_layers),
            exclude_read_ids_by_dataset=excluded,
            include_layer_qualities=bool(include_layer_qualities),
            infer_legacy_layers=bool(
                getattr(state, "infer_legacy_layers", True)
                if infer_legacy_layers is None
                else infer_legacy_layers
            ),
            legacy_nuc_min_size=int(
                getattr(state, "legacy_nuc_min_size", 90)
                if legacy_nuc_min_size is None
                else legacy_nuc_min_size
            ),
            strand_by_dataset=strands,
            lift_hap_by_dataset=dict(lift_hap_by_dataset or {}),
        )

    @property
    def region_width(self) -> int:
        return max(0, self.end - self.start)

    def with_region(self, *, chrom: Optional[str] = None, start: Optional[int] = None, end: Optional[int] = None) -> "AnalysisReadQuery":
        return replace(
            self,
            chrom=self.chrom if chrom is None else chrom,
            start=self.start if start is None else int(start),
            end=self.end if end is None else int(end),
        )

    def notebook_read_ids_for_dataset(self, dataset_id: str) -> Optional[list[str]]:
        return self.notebook_filter_by_dataset.get(dataset_id)

    def _explicit_read_ids_for_dataset(self, dataset_id: str) -> Optional[list[str]]:
        if dataset_id in self.read_ids_by_dataset:
            return self.read_ids_by_dataset[dataset_id]
        if len(self.dataset_ids) == 1 and self.singleton_read_ids is not None:
            return self.singleton_read_ids
        return None

    def read_ids_for_dataset(self, dataset_id: str) -> Optional[list[str]]:
        explicit = self._explicit_read_ids_for_dataset(dataset_id)
        if explicit is not None:
            return explicit
        return self.notebook_filter_by_dataset.get(dataset_id)

    def without_excluded(self, dataset_id: str, reads: list[dict]) -> list[dict]:
        """``reads`` without the ones the user hid in the panel (exclude_read_ids_by_dataset)."""
        hidden = self.exclude_read_ids_by_dataset.get(dataset_id)
        if not hidden:
            return reads
        from services.read_selection import read_matches_id_filter, with_graph_record_keys
        drop = with_graph_record_keys(list(hidden))
        return [read for read in reads if not read_matches_id_filter(read, drop)]

    def filter_reads_for_dataset(self, dataset_id: str, reads: list[dict], *, fallback_to_all: bool = False) -> list[dict]:
        reads = self.without_excluded(dataset_id, reads)
        explicit = self._explicit_read_ids_for_dataset(dataset_id)
        nb = self.notebook_filter_by_dataset.get(dataset_id)
        if explicit is None and nb is None:
            return reads
        from services.read_selection import filter_reads_by_ordinary_id_set, with_graph_record_keys
        filtered = reads
        if explicit is not None:
            if len(explicit) == 0:
                return []
            filtered = filter_reads_by_ordinary_id_set(filtered, with_graph_record_keys(explicit))
        if nb is not None:
            if len(nb) == 0:
                return []
            filtered = filter_reads_by_ordinary_id_set(filtered, with_graph_record_keys(nb))
        return filtered if filtered or not fallback_to_all else reads

    def cap_reads(self, reads: list[dict], *, namespace: str, label: str) -> list[dict]:
        if not self.max_reads or len(reads) <= self.max_reads:
            return reads
        return sample_stable_by_id(
            reads,
            self.max_reads,
            seed=f"{self.sample_seed}:{namespace}:{label}",
        )

    def build_working_set(
        self,
        state,
        dataset_id: str,
        *,
        chrom: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        spanning: Optional[bool] = None,
        read_ids: Optional[Sequence[str]] = None,
        include_methylation: Optional[bool] = None,
        include_layers: Optional[bool] = None,
        requested_layers: Optional[Iterable[str] | str] = None,
        include_layer_qualities: Optional[bool] = None,
        quality_filters: Optional[Iterable[dict]] = None,
        infer_legacy_layers: Optional[bool] = None,
        legacy_nuc_min_size: Optional[int] = None,
        broad_prefetch_multiplier: Optional[int] = None,
        force_reload: bool = False,
        lift_hap: Optional[str] = None,
        strand: Optional[str] = None,
        exact_read_ids: bool = False,
        allow_sampled_cache: bool = True,
        ignore_query_read_ids: bool = False,
    ) -> WorkingSet:
        from contextlib import nullcontext
        from services.lift.cohort import using_lift_cohort
        from services.working_sets import conjunctive_filter_groups, preserving_conjunctive_filter_groups, requiring_read_strand
        eff_strand = strand or self.strand_by_dataset.get(dataset_id)
        # When both a caller/query read_ids restriction AND an active server-side notebook filter
        # apply (and the caller has not already folded the notebook filter via ignore_query_read_ids),
        # enforce the notebook filter as an independent conjunctive group before Low-memory caps (Round 34 M4/M5).
        nb = self.notebook_filter_by_dataset.get(dataset_id)
        has_primary_ids = read_ids is not None or (not ignore_query_read_ids and self._explicit_read_ids_for_dataset(dataset_id) is not None)
        nb_group_ctx = nullcontext()
        if nb is not None and not ignore_query_read_ids and has_primary_ids:
            existing_groups = conjunctive_filter_groups.get() or ()
            nb_group_ctx = preserving_conjunctive_filter_groups([*existing_groups, nb])
        with using_lift_cohort(self.purpose, lift_hap or self.lift_hap_by_dataset.get(dataset_id), eff_strand), (
            requiring_read_strand(eff_strand) if eff_strand else nullcontext()
        ), nb_group_ctx:
            ws = self._build_working_set(state, dataset_id, chrom=chrom, start=start, end=end, spanning=spanning,
                                     read_ids=read_ids, include_methylation=include_methylation,
                                     include_layers=include_layers, requested_layers=requested_layers,
                                     include_layer_qualities=include_layer_qualities, quality_filters=quality_filters,
                                     infer_legacy_layers=infer_legacy_layers, legacy_nuc_min_size=legacy_nuc_min_size,
                                     broad_prefetch_multiplier=broad_prefetch_multiplier, force_reload=force_reload,
                                     exact_read_ids=exact_read_ids, allow_sampled_cache=allow_sampled_cache,
                                     ignore_query_read_ids=ignore_query_read_ids)
        if getattr(ws, "lift_cohort", None):
            self.cohort_descriptions[dataset_id] = ws.lift_cohort
        strand = strand or self.strand_by_dataset.get(dataset_id)
        if not strand or getattr(state.datasets.get(dataset_id), "data_type", None) == "bam_livelift":
            return ws
        from services.read_strand import filter_reads_by_strand, strand_calls, strand_totals
        reads = filter_reads_by_strand(ws.reads, strand, strand_calls(state, dataset_id))
        overlapping, spanning_count = strand_totals(ws.reads, reads, ws.total_overlapping, ws.end - ws.start)
        return WorkingSet(reads, overlapping, spanning_count, ws.chrom, ws.start, ws.end)

    def _build_working_set(
        self,
        state,
        dataset_id: str,
        *,
        chrom: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        spanning: Optional[bool] = None,
        read_ids: Optional[Sequence[str]] = None,
        include_methylation: Optional[bool] = None,
        include_layers: Optional[bool] = None,
        requested_layers: Optional[Iterable[str] | str] = None,
        include_layer_qualities: Optional[bool] = None,
        quality_filters: Optional[Iterable[dict]] = None,
        infer_legacy_layers: Optional[bool] = None,
        legacy_nuc_min_size: Optional[int] = None,
        broad_prefetch_multiplier: Optional[int] = None,
        force_reload: bool = False,
        exact_read_ids: bool = False,
        allow_sampled_cache: bool = True,
        ignore_query_read_ids: bool = False,
    ) -> WorkingSet:
        return state.build_working_set(
            dataset_id,
            chrom or self.chrom,
            self.start if start is None else int(start),
            self.end if end is None else int(end),
            self.spanning if spanning is None else bool(spanning),
            self.min_footprints,
            hide_uncalled=self.hide_uncalled,
            read_ids=(
                list(read_ids) if read_ids is not None
                else (None if ignore_query_read_ids else self.read_ids_for_dataset(dataset_id))
            ),
            include_methylation=self.include_methylation if include_methylation is None else bool(include_methylation),
            include_layers=self.include_layers if include_layers is None else bool(include_layers),
            requested_layers=self.requested_layers if requested_layers is None else requested_layers,
            include_layer_qualities=(
                self.include_layer_qualities
                if include_layer_qualities is None
                else bool(include_layer_qualities)
            ),
            quality_filters=quality_filters,
            infer_legacy_layers=self.infer_legacy_layers if infer_legacy_layers is None else bool(infer_legacy_layers),
            legacy_nuc_min_size=self.legacy_nuc_min_size if legacy_nuc_min_size is None else int(legacy_nuc_min_size),
            sample_seed=self.sample_seed,
            broad_prefetch_multiplier=broad_prefetch_multiplier,
            force_reload=force_reload,
            exact_read_ids=exact_read_ids,
            allow_sampled_cache=allow_sampled_cache,
        )

    def iter_working_sets(self, state):
        for dataset_id in self.dataset_ids:
            yield dataset_id, self.build_working_set(state, dataset_id)


_NOTEBOOK_FILTER_LOCK = threading.RLock()


def notebook_filter_lock() -> threading.RLock:
    """Shared lock serializing server-side notebook filter mutations and multi-dataset snapshots (Round 38 H1)."""
    return _NOTEBOOK_FILTER_LOCK


def notebook_read_filters() -> dict:
    """The notebook read filters (set_read_filter, by dataset id) the server holds; {} without a Jupyter runtime.
    Preserves active empty lists ``[]`` (which restrict to 0 reads) as distinct from cleared/unset filters (Round 38 H4)."""
    try:
        import state.runtime_state as runtime
        with _NOTEBOOK_FILTER_LOCK:
            filters = getattr(runtime.get_jupyter_runtime_state(), "read_filter", None) or {}
            return {str(k): [str(i) for i in v] for k, v in filters.items() if v is not None}
    except Exception:
        return {}


def _with_notebook_filter(dataset_ids, read_ids_by_dataset: dict, singleton) -> dict:
    """Each dataset's requested reads within its notebook read filter (a filter alone when nothing was requested)."""
    filters = notebook_read_filters()
    if not filters:
        return read_ids_by_dataset
    from services.read_selection import base_read_id
    out = dict(read_ids_by_dataset)
    for ds in dataset_ids:
        if ds not in filters:
            continue
        keep = filters[ds]
        if not keep:
            out[ds] = []
            continue
        current = out.get(ds)
        if current is None and singleton is not None and len(dataset_ids) == 1:
            current = singleton
        if current is None:
            out[ds] = list(keep)
        else:
            keep_set = set(keep) | {base_read_id(i) for i in keep}
            out[ds] = [i for i in current if i in keep_set or base_read_id(i) in keep_set]
    return out

