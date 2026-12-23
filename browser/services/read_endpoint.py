"""Shared assembly helpers for compact read endpoints."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import replace
import time
from typing import Optional

from models.domain import WorkingSet
from services.bam_handles import check_bam_index
from services.dataset_generation import dataset_generation
from services.read_pins import compact_read_id, with_pinned
from services.read_sampling import sampling_info
from services.analysis_query import AnalysisReadQuery
from services.circular_genome import (
    alignment_spans_cover,
    circular_chrom_size,
    circular_region_wraps,
    circular_view_segments,
    merge_compact_reads_by_id,
    shift_compact_read,
)
from services.read_metrics import (
    compute_compact_metaprofile_payload,
    compute_metaprofile_from_compact_reads,
    fill_small_gaps_in_read,
    sample_by_coverage,
    sample_stable_by_id,
    stable_seed_int,
)
from services.read_response_payloads import (
    compact_read_count_fields,
    compact_reads_available_layers,
    compact_reads_have_methylation,
    compact_reads_response_payload,
    sample_compact_reads_for_display,
    sort_compact_reads_for_display,
)
from services.read_route_helpers import (
    available_layers_for_response,
    build_direct_bam_reads,
    display_bam_loader,
    build_direct_bigbed_reads,
    load_direct_bigbed_marks,
    log_read_diagnostic,
    log_read_request,
    query_bool,
    query_int,
    unwrap_query_default,
)
from services.read_selection import (
    filter_reads_by_cluster_focus,
    filter_reads_by_id_set,
    filter_reads_by_min_footprints,
    is_read_spanning,
    read_matches_id_filter,
    cohort_read_id,
)
from services.read_quality_filters import active_quality_filters, apply_quality_filters, quality_filters_apply_to
from services.query_params import parse_csv_int_set, parse_csv_set
from services.working_sets import (
    _broad_cache_sync,
    build_sampled_display_working_set,
    find_broad_cache_entry,
    iter_broad_reads_overlapping_viewport,
    layer_key_has_payload,
    make_layer_key,
    normalize_requested_layers,
    project_broad_read_to_viewport,
    read_load_token,
)
from services.compact_read_loader import short_terminal_footprint_bp_for
from services.sv_events import (
    SV_MIN_LEN_DEFAULT,
    finalize_sv_payload,
    normalize_min_sv_len,
    sv_extraction_floor,
    sv_summary_for_reads,
)


def _sv_summary_scope(state, working_count: int) -> str:
    """'loaded' when a working-read cap truncated the reads the summary saw."""
    cap = int(getattr(state, "max_working_reads", 0) or 0)
    return "loaded" if cap > 0 and working_count >= cap else "all"


import contextvars as _contextvars
from contextlib import contextmanager as _contextmanager

# Hide read for the SV summary only (the hub's own SV feed; merge audit 63 Codex 321 r1 #17): read names the summary
# leaves out, as the read track matches its exclusions (a name, or the name without a segment suffix). The display
# reads are untouched (the panels hide their own).
_SV_SUMMARY_HIDDEN = _contextvars.ContextVar('sv_summary_hidden', default=frozenset())


@_contextmanager
def sv_summary_hidden(names):
    token = _SV_SUMMARY_HIDDEN.set(frozenset(str(x) for x in (names or ()) if x))
    try:
        yield
    finally:
        _SV_SUMMARY_HIDDEN.reset(token)


def _sv_summary_hidden_key():
    return tuple(sorted(_SV_SUMMARY_HIDDEN.get()))


def _attach_sv(payload: dict, *, summary_reads, display_reads_key: str = "reads",
               chrom: str, start: int, end: int, min_sv_len: int, include_summary: bool,
               scope: str = "all", precomputed=None, conflict_options=None,
               cohort_cache_host=None) -> dict:
    """Cut the payload's reads' ``sv`` to the view and add ``sv_summary``."""
    payload[display_reads_key] = finalize_sv_payload(payload.get(display_reads_key) or [], start, end, min_sv_len)
    hidden = _SV_SUMMARY_HIDDEN.get()
    if include_summary and hidden and summary_reads is not None and precomputed is None:
        # Every identity of a row (name, analysis id, record key, folded members), as the read track matches Hide read.
        # (A precomputed summary was counted without them already, over every candidate read: Codex 32 r3 #2.)
        from services.state_rules_runtime import _row_hidden
        summary_reads = [r for r in summary_reads if not _row_hidden(r, hidden)]
        cohort_cache_host = None
    if include_summary:
        summary = precomputed if precomputed is not None else (
            sv_summary_for_reads(
                summary_reads, start, end, min_sv_len, scope=scope, chrom=chrom,
                conflict_options=conflict_options, _cohort_cache_host=cohort_cache_host,
            )
            if summary_reads is not None else None)
        if summary:
            if precomputed is not None and summary.get("scope") != scope:
                summary = {**summary, "scope": scope}
            payload["sv_summary"] = summary
    return payload


def update_current_viewport(state, chrom: str, start: int, end: int) -> None:
    """Mirror the active read request region for Jupyter/live-client state."""
    if getattr(state, 'performance', {}).get('effective') == 'low':
        previous = getattr(state, '_current_chrom', None)
        old_start, old_end = getattr(state, '_current_start', start), getattr(state, '_current_end', end)
        if previous is not None and (previous != chrom or start > old_end + 1_000_000 or end < old_start - 1_000_000):
            from services.performance import release_caches
            release_caches(state)
    state._current_chrom = chrom
    state._current_start = start
    state._current_end = end


def bam_index_warning(dataset) -> Optional[str]:
    """Return the first BAM-index warning for a dataset, if any."""
    if getattr(dataset, "data_type", None) != "bam":
        return None
    if getattr(dataset, "is_unmaterialized_pool", None) and dataset.is_unmaterialized_pool():
        return None
    for bam_path in getattr(dataset, "paths", []) or []:
        warning = check_bam_index(bam_path)
        if warning:
            return warning
    return None


def consensus_overlay_source_layers(
    state,
    dataset,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    requested_layers,
) -> tuple[str, ...]:
    """Resolve physical producers for an active virtual consensus layer."""
    layers = requested_layers
    from services.consensus_workflow import active,source_layers
    if active(state,dataset_id,chrom,start,end):
        layers=source_layers(layers)
    return normalize_requested_layers(layers)


def apply_consensus_display_overlays(
    state,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    reads: list[dict],
    *,
    total_overlapping: int,
    total_spanning: int,
    projection_source=None,
    layer_key=None,
) -> list[dict]:
    """Project active consensus calls onto display reads on every fetch path.

    ``layer_key``: the request's layers (None = every layer). The rows keep only the scan-overlay layers it names:
    its display quality filters cover only those, so another scan layer would be drawn unfiltered.

    ``BrowserState.build_working_set`` already applies this projection, but
    the optimized display sampler and the direct BAM path intentionally bypass
    that method.  Keeping the final projection here prevents a successful run
    from populating the Cart without ever exposing its temporary consensus
    layer in the browser.
    """

    if not reads:
        return reads
    if state.__dict__.get('scan_registry'):
        # fiberhmm-scan states as layers on the display paths too (the fast sampler and the direct BAM path
        # bypass build_working_set); idempotent, so rows build_working_set already overlaid are unchanged.
        from services.scan.overlay import apply_scan_overlays
        reads = apply_scan_overlays(state, dataset_id, chrom, start, end, reads)
    working_set = WorkingSet(
        reads,
        total_overlapping,
        total_spanning,
        chrom,
        start,
        end,
    )
    from services.consensus_workflow import active
    if active(state,dataset_id,chrom,start,end):
        working_set=project_consensus_working_set(state,dataset_id,chrom,start,end,working_set,
            projection_source=projection_source)
    if state.__dict__.get('scan_registry'):
        from services.scan.overlay import without_unrequested_layers
        return without_unrequested_layers(state, dataset_id, working_set.reads, layer_key)
    return working_set.reads


def project_consensus_working_set(state,dataset_id,chrom,start,end,working_set,*,projection_source=None):
    """``working_set`` with the active consensus run projected onto its reads, once per request.

    Rows this request already projected (``projection_source`` is the working set
    they came from, unchanged) are kept as they are, and carry that projection's
    receipt so a later pass over them is skipped too. Anything else is projected
    (``apply_overlays`` itself reuses a projection saved on the same working set).
    """
    from services.consensus_workflow import apply_overlays,projected_subset_is_current
    if projection_source is not None and projected_subset_is_current(state,dataset_id,chrom,start,end,
            projection_source,working_set.reads):
        if working_set is not projection_source:
            working_set._consensus_overlay_receipt=projection_source._consensus_overlay_receipt
        return working_set
    return apply_overlays(state,dataset_id,chrom,start,end,working_set)


def needs_direct_read_load(
    dataset,
    *,
    min_fp_quality: int = 0,
    hide_terminal_gaps: bool = True,
    terminal_gap_threshold: int = 500,
    include_cigar: bool = False,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    ml_threshold: int = 125,
    include_methylation: bool = False,
    min_sv_len: int = SV_MIN_LEN_DEFAULT,
    include_sv_seq: bool = False,
) -> bool:
    """Return True when the request cannot use the standard working-set path."""
    from services.lift.capability import is_bam_backed
    is_bam = is_bam_backed(dataset)
    needs_bam_data = is_bam and (include_cigar or min_fp_quality > 0)
    return (
        needs_bam_data
        or include_duplicates
        or include_qcfail
        or not hide_terminal_gaps
        or terminal_gap_threshold != 500
        # Working sets are cached with marks at the default threshold.
        or (is_bam and include_methylation and int(ml_threshold) != 125)
        # ... and SV events at the default floor, without inserted bases.
        or (is_bam and (int(min_sv_len) < SV_MIN_LEN_DEFAULT or bool(include_sv_seq)))
    )


def scan_overlay_before_filters(state, dataset_id: str, chrom: str, start: int, end: int, reads: list[dict]) -> list[dict]:
    """Rows of ``[start, end)`` with the tables-mode scans' layers, put on before the quality filters (as the working
    set does), so the display post-pass over the window is a no-op and never restores a filtered mark."""
    if not state.__dict__.get('scan_registry'):
        return reads
    from services.scan.overlay import apply_scan_overlays
    return apply_scan_overlays(state, dataset_id, chrom, start, end, reads)


def apply_quality_filters_to_reads(reads: list[dict], filters) -> list[dict]:
    """The active quality gates on direct-loaded reads, as the working-set path applies them."""
    if not filters:
        return reads
    out: list[dict] = []
    for read in reads:
        if quality_filters_apply_to(read):
            read = apply_quality_filters(read, filters)
            if read is None:
                continue
        out.append(read)
    return out


NAMED_DECODE_MIN_IDS = 1
NAMED_ROWS_MAX_VIEWS = 4
NAMED_ROWS_MAX_ROWS = 120_000
NAMED_ROWS_MAX_DECODED_IDS = 16_000


def named_rows_key(state, dataset_id, chrom, start, end, *, ignore_spanning: bool = False, **options) -> tuple:
    """The identity of a view's named rows: the view, every load option and read filter (the request's read policy:
    Min footprints, Max gap, quality, duplicates, QC-fail, spanning unless shared, signal filters), the source's
    generation, circular topology, layer epochs, the read-end footprint cutoff and the scan overlay."""
    from services.read_policy import current_read_policy
    from services.working_sets import layer_epoch
    from services.compact_read_loader import short_terminal_footprint_bp_for
    overlay = ()
    if state.__dict__.get('scan_registry'):
        from services.scan.overlay import overlay_signature
        overlay = overlay_signature(state, dataset_id)
    policy = current_read_policy(state)
    policy_key = policy.key_without_spanning() if ignore_spanning else policy.key()
    return ('named-rows:v2', dataset_id, chrom, int(start), int(end), dataset_generation(state, dataset_id),
            int(circular_chrom_size(state, chrom) or 0),
            layer_epoch(state, dataset_id, options.get('layer_key')), policy_key,
            short_terminal_footprint_bp_for(state), int(getattr(state, 'max_working_reads', 0) or 0), overlay,
            repr(sorted(options.items(), key=lambda kv: kv[0])))


def _row_identity(read) -> tuple:
    """One row of a molecule (a molecule's alignments share its id)."""
    return (str(read.get('id')), read.get('reference_start'), read.get('reference_end'), read.get('strand'),
            read.get('segment'), read.get('flag'), read.get('is_supplementary'),
            read.get('library_id'), read.get('record_sha256'), read.get('alignment_occurrence'),
            read.get('source_index'), read.get('library'), read.get('source_id'))


def _named_row_spans(read: dict, region_width: int, layer_key) -> bool:
    """Spanning predicate aligned with working-set / broad-cache visible geometry."""
    from services.working_sets import _read_viewport_bounds
    bounds = _read_viewport_bounds(read, 0, region_width, layer_key)
    if bounds is not None:
        return bounds[2]
    return is_read_spanning(read, region_width)


def named_rows_working_set(state, key, ids: set, build, chrom, start, end, *, layer_key=None, prefiltered_spanning: bool = False):
    """The working set of the named reads: rows decoded for this view and options before are reused, only the ids
    not decoded yet are decoded (``build(ids)``: the scoped build). Its totals are the named reads' (overlapping: the
    rows; spanning: each row's pre-quality-filter spanning status captured during projection, or visible geometry when
    unavailable). Returns (working set, ids decoded now). Low memory keeps nothing."""
    from collections import OrderedDict
    from services.working_sets import pre_qf_spanning_sink

    def _run_build(target_ids: list) -> tuple[list[dict], dict[tuple, bool]]:
        id_spans: dict[tuple, bool] = {}
        token = pre_qf_spanning_sink.set(id_spans)
        try:
            fresh = build(target_ids)
        finally:
            pre_qf_spanning_sink.reset(token)
        return list(fresh.reads), id_spans

    spans_by_ident: dict[tuple, bool] = {}
    cache_lock, _inflight = _broad_cache_sync(state)
    use_cache = False
    prior_rows: dict = {}
    prior_spans: dict = {}
    prior_decoded: set = set()
    rows = None
    missing: set = set(ids)
    # Check effective performance mode INSIDE cache_lock so switching to Low memory cannot race
    # an in-flight Standard/High request into recreating _named_rows_cache (Round 30 M14).
    with cache_lock:
        if getattr(state, 'performance', {}).get('effective') != 'low':
            use_cache = True
            store = state.__dict__.get('_named_rows_cache')
            entry = store.get(key) if isinstance(store, dict) else None
            if entry is not None:
                store.move_to_end(key)
            missing = set(ids) - entry['decoded'] if entry is not None else set(ids)
            if not missing:
                rows = list(entry['rows'].values())
                spans_by_ident = dict(entry.get('spans') or {})
            elif entry is not None:
                # Snapshot hit rows before releasing cache_lock so concurrent eviction
                # while building `missing` never loses already-cached hits (Round 29 M9).
                prior_rows = dict(entry['rows'])
                prior_spans = dict(entry.get('spans') or {})
                prior_decoded = set(entry['decoded'])
    if not use_cache:
        rows, spans_by_ident = _run_build(sorted(ids))
        missing = ids
    else:
        if missing:
            fresh_reads, fresh_spans = _run_build(sorted(missing))
            with cache_lock:
                # Re-check effective mode and dataset generation under cache_lock before storing
                # so switching to Low memory or invalidating caches mid-build never recreates
                # _named_rows_cache (Round 30 M14).
                can_store = (
                    getattr(state, 'performance', {}).get('effective') != 'low'
                    and dataset_generation(state, key[1]) == key[5]
                )
                store = state.__dict__.setdefault('_named_rows_cache', OrderedDict()) if can_store else None
                entry = store.get(key) if store is not None else None
                if entry is None:
                    entry = {
                        'decoded': set(prior_decoded),
                        'rows': dict(prior_rows),
                        'spans': dict(prior_spans),
                    }
                elif prior_rows:
                    for ident, row in prior_rows.items():
                        if ident not in entry['rows']:
                            entry['rows'][ident] = row
                    entry_spans_pre = entry.setdefault('spans', {})
                    for ident, sp in prior_spans.items():
                        if ident not in entry_spans_pre:
                            entry_spans_pre[ident] = sp
                entry_spans = entry.setdefault('spans', {})
                for read in fresh_reads:
                    ident = _row_identity(read)
                    if ident not in entry['rows']:
                        entry['rows'][ident] = read
                    if ident in fresh_spans and ident not in entry_spans:
                        entry_spans[ident] = fresh_spans[ident]
                entry['decoded'] |= missing
                if len(entry['decoded']) > NAMED_ROWS_MAX_DECODED_IDS:
                    # Bound retained absent read identities WITHOUT promoting unqueried row
                    # identities into completed filter keys (strict intersection: Round 30 M10).
                    present_ids = set()
                    for r_cached in entry['rows'].values():
                        if r_cached.get('id') is not None:
                            present_ids.add(str(r_cached['id']))
                        if r_cached.get('analysis_id') is not None:
                            present_ids.add(str(r_cached['analysis_id']))
                    entry['decoded'] = entry['decoded'] & present_ids
                rows = list(entry['rows'].values())
                spans_by_ident = dict(entry_spans)
                if store is not None:
                    if len(entry['rows']) <= NAMED_ROWS_MAX_ROWS and len(entry['decoded']) <= NAMED_ROWS_MAX_DECODED_IDS:
                        store[key] = entry
                        store.move_to_end(key)
                        while (
                            len(store) > NAMED_ROWS_MAX_VIEWS
                            or sum(len(e['rows']) for e in store.values()) > NAMED_ROWS_MAX_ROWS
                            or sum(len(e['decoded']) for e in store.values()) > NAMED_ROWS_MAX_DECODED_IDS
                        ):
                            if len(store) == 1:
                                break
                            store.popitem(last=False)
                    else:
                        store.pop(key, None)
        rows.sort(key=lambda r: (r.get('reference_start') or 0, str(r.get('id'))))
    from services.read_selection import filter_reads_by_ordinary_id_set
    reads = filter_reads_by_ordinary_id_set(rows, set(ids))
    region_width = end - start

    def _row_spans(r: dict) -> bool:
        if prefiltered_spanning:
            return True
        ident = _row_identity(r)
        if ident in spans_by_ident:
            return spans_by_ident[ident]
        return _named_row_spans(r, region_width, layer_key)

    total_spanning = sum(1 for r in reads if _row_spans(r))
    ws = WorkingSet(reads, len(reads), total_spanning, chrom, start, end)
    ws._named_row_spans_map = spans_by_ident
    return ws, len(missing)


NAMED_SV_MEMO_MAX = 32
# Named reads from which a load asking for it (defer_sv_summary) answers before its SV summary.
NAMED_SV_DEFER_MIN_READS = 3000


def sv_reads_digest(reads) -> str:
    """The rows an SV summary counts, by record (library, analysis id, alignment): two libraries' reads that share a
    QNAME are different reads."""
    import hashlib
    h = hashlib.blake2b(digest_size=16)
    for ident in sorted(repr((str(r.get('library_id', '')), str(r.get('analysis_id') or r.get('id')),
                              r.get('reference_start'), r.get('reference_end'), r.get('alignment_occurrence')))
                        for r in reads):
        h.update(ident.encode()); h.update(b'\0')
    return h.hexdigest()


# The SV summary key of the named load being built (compact_reads_payload_for_request: a deferred load says it, and
# its follow-up checks it, so the follow-up never counts other reads or another policy than the load it follows).
_sv_key_sink: ContextVar = ContextVar('_sv_key_sink', default=None)


def named_sv_summary(state, key, reads, compute):
    """A named load's SV summary, kept per view key and the reads it counts (a hide/show back to clusters shown
    before counts the same reads again)."""
    import hashlib
    from collections import OrderedDict
    memo_key = (key, len(reads), sv_reads_digest(reads))
    sink = _sv_key_sink.get()
    if sink is not None and 'key' not in sink:
        sink['key'] = hashlib.blake2b(repr(memo_key).encode(), digest_size=16).hexdigest()
    cache_lock, _inflight = _broad_cache_sync(state)
    with cache_lock:
        memo = state.__dict__.setdefault('_named_sv_memo', OrderedDict())
        if memo_key in memo:
            memo.move_to_end(memo_key)
            return memo[memo_key], True
    if compute is None:   # a peek: kept or not
        return None, False
    summary = compute()
    with cache_lock:
        memo[memo_key] = summary
        while len(memo) > NAMED_SV_MEMO_MAX:
            memo.popitem(last=False)
    return summary, False


def named_display_order(reads) -> list:
    """A load naming its reads on a BAM orders them by position, then name (as rows of one molecule keep theirs):
    the display sample and the drawn order do not then depend on how the rows were decoded (a full decode keeps the
    file's order of reads at one position; a named decode gathers them from several decodes)."""
    return sorted(reads, key=lambda r: (r.get('reference_start') if isinstance(r.get('reference_start'), int) else -1,
                                        str(r.get('id')), r.get('alignment_occurrence') or 0,
                                        r.get('reference_end') if isinstance(r.get('reference_end'), int) else -1))


def named_order_applies(dataset, filter_ids) -> bool:
    return bool(filter_ids) and getattr(dataset, "data_type", None) == "bam" and not any(
        i.startswith("lift-") for i in parse_csv_set(filter_ids))


def named_decode_scope(dataset, filter_ids, *, exact_ids: bool = False) -> Optional[dict]:
    """The decode scope of a request naming its reads on a BAM (None: decode the view): the named records (and the
    record names of named segments / placements, as the id cut below matches them), with a digest for the cache key."""
    if not filter_ids or getattr(dataset, "data_type", None) != "bam":
        return None
    ids = parse_csv_set(filter_ids)
    if len(ids) < NAMED_DECODE_MIN_IDS:
        return None
    # Native multi-library datasets qualify rows with opaque alignment-record:... IDs
    # after decoding (qualified_display_rows); raw BAM QNAME pre-filtering cannot match them.
    from services.working_sets import _has_unresolved_qualified_ids
    if _has_unresolved_qualified_ids(ids, dataset):
        return None
    # A plain BAM's rows are keyed by QNAME (segments with a numeric suffix); a lift / graph identity names a record
    # another way: decode the view.
    if any(i.startswith("lift-") for i in ids):
        return None
    import hashlib
    import re
    from services.read_selection import base_read_id
    raw_aliases = frozenset() if exact_ids else frozenset({base_read_id(i) for i in ids} | {re.sub(r'_\d+$', '', i) for i in ids})
    digest = hashlib.blake2b('\n'.join(sorted(ids)).encode('utf-8', 'surrogateescape'), digest_size=12).hexdigest()
    suffix = ":exact" if exact_ids else ""
    return {
        "scope": dict(only_ids=frozenset(ids), raw_aliases=raw_aliases, exact_ids=bool(exact_ids)),
        "digest": f"{len(ids)}:{digest}{suffix}",
    }


def load_direct_reads_for_dataset(
    state,
    dataset,
    *,
    chrom: str,
    start: int,
    end: int,
    spanning_only: bool,
    include_methylation: bool,
    ml_threshold: int,
    min_fp_quality: int,
    include_cigar: bool,
    hide_terminal_gaps: bool,
    terminal_gap_threshold: int,
    include_layers: bool,
    requested_layers,
    include_layer_qualities: bool,
    infer_legacy_layers: bool,
    legacy_nuc_min_size: int,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    min_footprints: int = 0,
    short_terminal_footprint_bp: Optional[int] = None,
    sv_min_len: int = SV_MIN_LEN_DEFAULT,
    include_sv_seq: bool = False,
    include_mismatches: bool = True,
    detail_view=None,
    hide_uncalled: bool = True,
    sample: bool = True,
) -> list[dict]:
    """Load compact reads directly from BAM/BigBed for non-cacheable options. ``sample=False``: no low-memory
    sampling (a request naming its reads: the sample would drop named reads before filter_ids; Codex r9 H2).

    ``short_terminal_footprint_bp``: the read-end footprint cutoff, captured
    once by the caller (default: the workspace's current one)."""
    if short_terminal_footprint_bp is None:
        short_terminal_footprint_bp = short_terminal_footprint_bp_for(state)
    chrom_size = circular_chrom_size(state, chrom)
    if chrom_size and circular_region_wraps(start, end, chrom_size):
        merged_inputs: list[dict] = []
        for segment in circular_view_segments(start, end, chrom_size):
            segment_reads = load_direct_reads_for_dataset(
                state,
                dataset,
                chrom=chrom,
                start=segment.ref_start,
                end=segment.ref_end,
                spanning_only=False,
                include_methylation=include_methylation,
                ml_threshold=ml_threshold,
                min_fp_quality=min_fp_quality,
                include_cigar=include_cigar,
                include_mismatches=include_mismatches, detail_view=detail_view,
                hide_terminal_gaps=hide_terminal_gaps,
                terminal_gap_threshold=terminal_gap_threshold,
                include_layers=include_layers,
                requested_layers=requested_layers,
                include_layer_qualities=include_layer_qualities,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                min_footprints=min_footprints,
                short_terminal_footprint_bp=short_terminal_footprint_bp,
                sv_min_len=sv_min_len,
                include_sv_seq=include_sv_seq,
                hide_uncalled=hide_uncalled, sample=sample,
            )
            segment_reads = scan_overlay_before_filters(state, getattr(dataset, 'id', '') or '', chrom, segment.ref_start,
                                                       segment.ref_end, segment_reads)
            shift = segment.logical_start - start
            merged_inputs.extend(shift_compact_read(read, shift, segment.logical_start - segment.ref_start)
                for read in segment_reads)
        merged = merge_compact_reads_by_id(merged_inputs)
        from services.scan.overlay import rewindow_receipts
        merged = rewindow_receipts(merged, chrom, start, end)
        if spanning_only:
            region_width = end - start
            return [read for read in merged if is_read_spanning(read, region_width)]
        return merged

    # The same loader as the working-set path (companion and derived-layer
    # files, marks), with the direct-only options on the primary loads.
    from services.working_sets import _load_broad_reads, make_layer_key, working_set_sample_level
    from services.read_pins import current_pins
    from services.read_sampling import sample_level
    from services.lift.reads import display_sampling

    reads = _load_broad_reads(
        dataset=dataset,
        dataset_id=getattr(dataset, "id", "") or "",
        chrom=chrom,
        broad_start=start,
        broad_end=end,
        broad_width=end - start,
        state=state,
        include_methylation=include_methylation,
        layer_key=make_layer_key(include_layers, requested_layers or None),
        include_layer_qualities=include_layer_qualities,
        build_bam_reads=display_bam_loader(state, build_direct_bam_reads),
        build_bigbed_reads=build_direct_bigbed_reads,
        load_bigbed_marks=load_direct_bigbed_marks,
        infer_legacy_layers=infer_legacy_layers,
        legacy_nuc_min_size=legacy_nuc_min_size,
        min_footprints=min_footprints,
        hide_uncalled=hide_uncalled,
        ml_threshold=ml_threshold,
        short_terminal_footprint_bp=short_terminal_footprint_bp,
        sample_level=(
            (
                sample_level(state, dataset, chrom, start, end)
                if display_sampling(dataset)
                else working_set_sample_level(state, dataset, chrom, start, end)
            )
            if sample
            and not any(str(pin).startswith("alignment-record:") for pin in current_pins())
            and (getattr(state, 'performance', {}).get('effective') == 'low' or display_sampling(dataset))
            else 0
        ),
        # Spanning is judged by the loaders on the alignment's extent: with
        # terminal gaps hidden, a read's intervals start at its first footprint.
        bam_read_options=dict(
            **({"target_fasta": getattr(state, "fasta", None), "include_mismatches": include_mismatches, "detail_view": detail_view} if dataset.data_type == "bam_livelift" else {}),
            spanning_only=spanning_only,
            min_fp_quality=min_fp_quality,
            include_cigar=include_cigar,
            hide_terminal_gaps=hide_terminal_gaps,
            terminal_gap_threshold=terminal_gap_threshold,
            include_duplicates=include_duplicates, include_qcfail=include_qcfail,
            sv_min_len=sv_min_len,
            include_sv_seq=include_sv_seq,
        ),
        bigbed_read_options=dict(
            spanning_only=spanning_only,
            hide_terminal_gaps=hide_terminal_gaps,
            terminal_gap_threshold=terminal_gap_threshold,
            include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        ),
    )
    if getattr(dataset, "data_type", None) == "bam_livelift" and spanning_only:
        # The source loader never applies target spanning. Direct combined
        # requests must use the same body rule as compact and broad crops.
        reads = [read for read in reads if is_read_spanning(read, end - start)]
    return reads


def _has_alignment_bounds(read) -> bool:
    """A BAM compact read's absolute alignment extent (its projection identity)."""
    return isinstance(read.get("reference_start"), int) and isinstance(read.get("reference_end"), int)


def apply_min_footprint_filter(reads: list[dict], dataset, min_footprints: int) -> list[dict]:
    """Apply the shared min-footprints filter only when footprint data exists."""
    if min_footprints <= 0 or not getattr(dataset, "available_layers", {}).get("footprint", True):
        return reads
    return filter_reads_by_min_footprints(
        reads,
        min_footprints,
        has_footprint_layer=True,
    )


def quality_filters_require_full_projection(filters) -> bool:
    """Return True when quality filters can change primary read membership."""
    for filt in filters or []:
        if filt.get("min_value", 0) <= 0:
            continue
        layer = str(filt.get("layer", "*") or "*")
        quality_name = str(filt.get("quality_name", "") or "")
        if layer in {"nuc", "footprint"}:
            return True
        if layer == "*" and quality_name in {"", "nq"}:
            return True
    return False


def quality_filters_for_display_layers(filters, layer_key) -> list[dict]:
    """Restrict display-only quality filters to payload layers the UI requested.

    Backend analysis paths still use the full global filter set. The read-display
    fast path can skip a hidden layer's visual quality gate so a default FIRE
    filter does not force FIRE payloads into every ordinary nuc/TF viewport.
    """
    if not filters:
        return []
    if layer_key is None:
        return [dict(filt) for filt in filters if filt.get("min_value", 0) > 0]
    if layer_key == ():
        # No layers: a nucleosome-quality filter still applies to the read's own footprints (their nq), as analyses
        # apply it (3.1.5; it was dropped here). Other filters touch only layers.
        return [dict(filt) for filt in filters if filt.get("min_value", 0) > 0
                and str(filt.get("layer", "*") or "*") in {"*", "nuc"} and filt.get("quality_name") == "nq"]

    requested = set(layer_key)
    out: list[dict] = []
    for filt in filters:
        if filt.get("min_value", 0) <= 0:
            continue
        layer = str(filt.get("layer", "*") or "*")
        if layer == "*":
            # Every layer, the requested ones included: analyses apply it to them, so the display must too
            # (3.1.5; it was skipped here, and a Python-client ``*/tq >= 200`` showed calls analyses dropped).
            out.append(dict(filt))
            continue
        if layer in requested:
            out.append(dict(filt))
            continue
        if layer == "nuc" and filt.get("quality_name") == "nq":
            # Also judges the read's own footprints (their nq), whichever layers the view asked for, as analyses
            # apply it (3.1.5 integration audit r2 #4).
            out.append(dict(filt))
            continue
        if (layer == "fire" and "msp" in requested) or (layer == "msp" and "fire" in requested):
            out.append(dict(filt))
    return out


def compact_metaprofile_for_reads(
    reads: list[dict],
    *,
    region_width: int,
    requested_layers,
    profile_max_reads: int,
) -> tuple[Optional[dict], int]:
    if not reads:
        return None, 0
    profile_reads = reads
    if profile_max_reads > 0 and len(profile_reads) > profile_max_reads:
        profile_reads = sample_compact_reads_for_display(
            profile_reads,
            profile_max_reads,
            region_width,
            sample_by_coverage,
            keep_pinned=False,
        )
    return (
        compute_compact_metaprofile_payload(
            profile_reads,
            region_width,
            list(requested_layers or []),
            include_legacy_profiles=False,
        ),
        len(profile_reads),
    )


def _compact_reads_payload(
    state,
    *,
    chrom: str,
    start: int,
    end: int,
    max_reads: int = 500,
    spanning: bool = False,
    dataset_id: Optional[str] = None,
    include_methylation: bool = False,
    include_layers: bool = False,
    layer_names: Optional[str] = None,
    include_layer_qualities: bool = True,
    ml_threshold: int = 125,
    fill_gap_size: Optional[int] = None,
    min_fp_quality: int = 0,
    min_footprints: int = 0,
    hide_uncalled: Optional[bool] = None,
    cluster_focus: Optional[str] = None,
    filter_ids: Optional[str | list[str]] = None,  # a list: exact names (a registered read set)
    filter_groups: Optional[list[frozenset[str]]] = None,
    exact_filter_ids: bool = False,
    include_cigar: bool = False,
    include_mismatches: bool = True,
    hide_terminal_gaps: bool = True,
    terminal_gap_threshold: int = 500,
    infer_legacy_layers: bool = True,
    legacy_nuc_min_size: int = 90,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    include_metaprofile: bool = False,
    profile_max_reads: int = 1000,
    metaprofile_layers: Optional[str] = None,
    sample_seed: Optional[str] = None,
    strand: Optional[str] = None,
    min_sv_len: int = SV_MIN_LEN_DEFAULT,
    include_sv_seq: bool = False,
    include_sv_summary: bool = True,
    sv_conflict_options=None,
    full_working_set: bool = False,
    viewport_start: Optional[int] = None,
    viewport_end: Optional[int] = None,
    lift_hap: Optional[str] = None,
    defer_sv_summary: bool = False,
) -> dict:
    """Build the `/api/reads/compact` payload for one dataset.

    A deep BAM view loads a stable sample of its reads (services/read_sampling.py)
    and says so in ``working_sampling``; ``full_working_set`` loads every read."""
    full_working_set = query_bool(full_working_set, False)
    exact_filter_ids = query_bool(exact_filter_ids, False)
    active_filter_groups = [frozenset(str(x) for x in g if x) for g in (filter_groups or ()) if g is not None] or None
    min_sv_len = normalize_min_sv_len(unwrap_query_default(min_sv_len, SV_MIN_LEN_DEFAULT))
    include_sv_seq = query_bool(include_sv_seq, False)
    include_sv_summary = query_bool(include_sv_summary, True)
    defer_sv_summary = query_bool(defer_sv_summary, False)
    lift_hap = unwrap_query_default(lift_hap, None) or None
    sv_floor = sv_extraction_floor(min_sv_len)
    from services.read_strand import cached_read_strand, filter_reads_by_strand, normalize_strand, strand_calls, strand_totals
    strand = normalize_strand(unwrap_query_default(strand, None))
    if strand:
        # A read's strand comes from its deamination marks.
        include_methylation = True
    t0 = time.time()
    server_timings: dict[str, float] = {}
    def phase_ms(started_at: float) -> float:
        return (time.perf_counter() - started_at) * 1000

    infer_legacy_layers = query_bool(infer_legacy_layers, True)
    legacy_nuc_min_size = query_int(legacy_nuc_min_size, 90)
    include_metaprofile = query_bool(include_metaprofile, False)
    include_duplicates = query_bool(include_duplicates, False)
    include_qcfail = query_bool(include_qcfail, False)
    profile_max_reads = query_int(profile_max_reads, 1000)
    layer_names = unwrap_query_default(layer_names, None)
    metaprofile_layers = unwrap_query_default(metaprofile_layers, None)
    requested_layers = normalize_requested_layers(layer_names)
    requested_metaprofile_layers = normalize_requested_layers(metaprofile_layers) or requested_layers
    query = AnalysisReadQuery.from_request(
        state,
        capability="compact_reads",
        chrom=chrom,
        start=start,
        end=end,
        spanning=spanning,
        dataset_id=dataset_id,
        sample_seed=sample_seed,
        min_footprints=min_footprints,
        hide_uncalled=hide_uncalled,
        include_methylation=include_methylation,
        include_layers=include_layers,
        requested_layers=requested_layers,
        include_layer_qualities=include_layer_qualities,
        infer_legacy_layers=infer_legacy_layers,
        legacy_nuc_min_size=legacy_nuc_min_size,
    )
    sample_seed = query.sample_seed
    dataset_id = query.dataset_ids[0] if query.dataset_ids else None
    # Classified after the dataset is resolved: a request without dataset_id gets the default dataset,
    # which may be lifted (its display filter, SV summary and reuse rules depend on it).
    from services.lift.capability import is_lifted
    lifted_dataset = is_lifted(state.datasets.get(dataset_id)) if dataset_id else False
    if lifted_dataset:
        # A live-lift panel: no SV summary (its connectors are not SVs; capability table §3.10) and no
        # metaprofile (§3.10: forced off until the body-span helpers land, with a notice).
        include_sv_summary = False
        include_metaprofile = False
    else:
        lift_hap = None  # a haplotype rule means nothing to a native dataset
    from services.lift.reads import filter_lift_display
    lift_dataset = state.datasets.get(dataset_id) if lifted_dataset else None

    def filter_lift_hap(reads, hap):
        # A lifted panel's rows: its haplotype, and the display settings for supplementary/alternative rows.
        return filter_lift_display(reads, lift_dataset, hap)
    calls = strand_calls(state, dataset_id) if strand or lifted_dataset else None
    chrom = query.chrom
    start = query.start
    end = query.end
    spanning = query.spanning
    region_width = end - start

    # An active consensus run is a live, temporary annotation layer.  Force
    # its molecular TF geometry into the display request even when the client
    # has not discovered the consensus layer yet.  This is especially important
    # for the optimized broad-cache sampler, which bypasses BrowserState's
    # normal working-set projection.
    from services.consensus_workflow import active as consensus_active
    active_consensus=bool(dataset_id) and consensus_active(state,dataset_id,chrom,start,end)
    if active_consensus:
        consensus_dataset = state.get_dataset(dataset_id)
        query = replace(
            query,
            include_layers=True,
            requested_layers=consensus_overlay_source_layers(
                state,
                consensus_dataset,
                dataset_id,
                chrom,
                start,
                end,
                query.requested_layers,
            ),
            include_layer_qualities=True,
        )
        include_layer_qualities = True
    requested_layers = query.requested_layers
    layer_key = make_layer_key(query.include_layers, requested_layers)
    include_layers = layer_key_has_payload(layer_key)
    if include_layers and quality_filters_for_display_layers(active_quality_filters(state), layer_key):
        # The display applies these filters to the layers it loads: without their quality values a wildcard
        # filter would pass every call (as if the layer had no such quality) while analyses drop them (3.1.5).
        include_layer_qualities = True

    from services.read_stream import is_prefetch
    if not is_prefetch():
        if viewport_start is not None and viewport_end is not None and start <= viewport_start < viewport_end <= end:
            update_current_viewport(state, chrom, viewport_start, viewport_end)
        else:
            update_current_viewport(state, chrom, start, end)

    # Snapshot (dataset, generation) atomically under state_lock BEFORE needs_direct_read_load
    # so mid-request dataset replacement under the same ID can never decode the old dataset
    # under the replacement's generation and contaminate _methylation_cache (Round 31 H2).
    from services.genome_loading import state_lock
    with state_lock(state):
        dataset = state.get_dataset(dataset_id) if dataset_id else None
        captured_generation = dataset_generation(state, dataset_id) if dataset is not None else None
    if not dataset:
        return compact_reads_response_payload(
            display_reads=[],
            width=region_width,
            dataset_id=dataset_id,
            working_count=0,
            total_in_scope=0,
            total_spanning=0,
            total_overlapping=0,
            success=False,
            error=f"Dataset '{dataset_id}' not found",
        )

    # Uncalled reads: hidden at every Min footprints unless "All reads, including uncalled" (BAM only).
    from services.working_sets import effective_hide_uncalled
    hide_uncalled = effective_hide_uncalled(dataset, query.hide_uncalled)
    bam_warning = bam_index_warning(dataset)
    needs_direct_load = needs_direct_read_load(
        dataset,
        min_fp_quality=min_fp_quality,
        hide_terminal_gaps=hide_terminal_gaps,
        terminal_gap_threshold=terminal_gap_threshold,
        include_cigar=include_cigar,
        include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        ml_threshold=ml_threshold,
        include_methylation=include_methylation,
        min_sv_len=min_sv_len,
        include_sv_seq=include_sv_seq,
    )

    focus_clusters = None
    if cluster_focus:
        try:
            focus_clusters = parse_csv_int_set(cluster_focus)
            log_read_diagnostic(f"  Cluster focus: {focus_clusters}")
        except Exception as exc:
            log_read_diagnostic(f"  Warning: invalid cluster_focus '{cluster_focus}': {exc}")

    cluster_assignments = dataset.cluster_assignments if dataset else {}
    # Pre-cap exact identity set for public cluster_focus so Low-memory working caps
    # cannot drop focused cluster members before focus filtering runs (Round 33 M7).
    focus_active = bool(focus_clusters and cluster_assignments)
    focus_id_set: Optional[set[str]] = (
        {str(rid) for rid, cid in cluster_assignments.items() if cid in focus_clusters}
        if focus_active else None
    )
    from services.working_sets import _has_unresolved_qualified_ids
    filter_ids_parsed = parse_csv_set(filter_ids) if filter_ids else set()
    has_qual_filter_ids = bool(filter_ids_parsed) and (
        _has_unresolved_qualified_ids(filter_ids_parsed, dataset)
        or any(str(x).startswith("lift-") for x in filter_ids_parsed)
    )
    has_qual_groups_all = bool(active_filter_groups) and any(
        _has_unresolved_qualified_ids(g, dataset) or any(str(x).startswith("lift-") for x in g)
        for g in active_filter_groups
    )
    has_qual_focus = bool(focus_id_set) and (
        _has_unresolved_qualified_ids(focus_id_set, dataset)
        or any(str(x).startswith("lift-") for x in focus_id_set)
    )
    is_multi_lib_strand = bool(strand) and bool(getattr(dataset, "molecule_groups", None))
    # When cluster_focus is active and all supplied restrictions are native non-qualified IDs,
    # compute the exact surviving focused subset up front so both direct and working-set paths
    # admit only focused reads before applying Low-memory caps (Round 33 M7).
    exact_focus_pre_ids: Optional[set[str]] = None
    if focus_active and not has_qual_focus and not has_qual_filter_ids and not has_qual_groups_all:
        cand = set(focus_id_set or ())
        if filter_ids_parsed:
            if exact_filter_ids:
                cand = {fid for fid in cand if fid in filter_ids_parsed}
            else:
                from services.read_selection import ordinary_filter_aliases, read_matches_ordinary_filter
                # Precompute ordinary aliases ONCE per request (avoiding O(|focus|*|filter|) work; Round 34 M9).
                pre_ord_aliases = ordinary_filter_aliases(filter_ids_parsed)
                cand = {fid for fid in cand if read_matches_ordinary_filter(fid, filter_ids_parsed, raw_aliases=pre_ord_aliases)}
        if active_filter_groups:
            from services.read_selection import compile_filter_groups, read_matches_compiled_groups
            compiled_focus_groups = compile_filter_groups(active_filter_groups)
            cand = {
                fid for fid in cand
                if read_matches_compiled_groups(fid, compiled_focus_groups)
            }
        exact_focus_pre_ids = cand

    if needs_direct_load:
        direct_min_footprints = (
            min_footprints
            if getattr(dataset, "available_layers", {}).get("footprint", True)
            else 0
        )
        direct_terminal_bp = short_terminal_footprint_bp_for(state)
        # Low memory samples direct loads too (load_direct_reads_for_dataset): the level, and
        # the pinned reads outside the sample that load parses, are part of its identity.
        from services.read_sampling import sample_level as _sample_level
        from services.working_sets import working_set_sample_level as _ws_sample_level
        from services.lift.reads import display_sampling, lift_identity
        from services.read_pins import current_pins as _current_pins
        has_qual_pin = any(str(pin).startswith("alignment-record:") for pin in _current_pins())
        direct_sample = not filter_ids and not active_filter_groups and not has_qual_pin and not focus_active   # named reads, focus & qualified pins load unsampled (Codex r9 H2 / r28 M7 / r33 M7)
        if direct_sample and display_sampling(dataset):
            direct_level = _sample_level(state, dataset, chrom, start, end)
        elif direct_sample and getattr(state, 'performance', {}).get('effective') == 'low':
            direct_level = _ws_sample_level(state, dataset, chrom, start, end)
        else:
            direct_level = 0
        from services.sv_alleles import reference_identity
        # Only live-lift loads consume detail_view (load_direct_reads_for_dataset); plain BAM/BigBed
        # direct caches are pan-invariant so viewport_start/viewport_end must not split their keys.
        direct_detail_view = (
            (viewport_start, viewport_end)
            if getattr(dataset, "data_type", None) == "bam_livelift"
            else (None, None)
        )
        # Direct loads always decode spanning_only=False and filter spanning in memory below,
        # so the cache key stays spanning-independent (keeping tuple index 4 fixed as False for
        # containment/edge slice comparisons key[:2] / key[4:]).
        methyl_cache_key = (
            dataset_id,
            chrom,
            start,
            end,
            False,
            include_methylation,
            ml_threshold,
            min_fp_quality,
            include_cigar,
            layer_key,
            bool(include_layer_qualities),
            hide_terminal_gaps,
            terminal_gap_threshold,
            infer_legacy_layers,
            legacy_nuc_min_size,
            include_duplicates, include_qcfail,
            direct_min_footprints,
            read_load_token(state, chrom, direct_terminal_bp, sample_level=direct_level),
            min_sv_len,
            include_sv_seq,
            hide_uncalled,
            (getattr(getattr(state, "fasta", None), "filename", None), id(getattr(state, "fasta", None))),
            lift_identity(dataset),
            bool(include_mismatches), direct_detail_view[0], direct_detail_view[1],
            reference_identity(state),
        )

        if not hasattr(state, "_methylation_cache"):
            state._methylation_cache = {}
        # A request naming its reads (a cluster cohort, a read filter's ids) on a BAM decodes only those records
        # (services/read_sampling.py: the others cost their decompression only) unless the whole view is cached
        # already. The rows are the full load's own (the read filters, Max gap and the id cut below run on them as
        # they do on a full load); the totals are then the request scope's (the named reads in view). Cached under
        # the view key plus the ids' digest.
        named_scope = named_decode_scope(dataset, filter_ids, exact_ids=exact_filter_ids) if (direct_sample is False and filter_ids) else None
        full_cache_key = methyl_cache_key
        # Separate named-count semantics from raw QNAME decode eligibility so unresolved
        # native qualified IDs still report named-cohort totals on direct loads.
        named_request = named_scope is not None or (
            direct_sample is False and filter_ids is not None and named_order_applies(dataset, filter_ids)
        )
        # Low-memory direct loads with ordinary filter_ids, conjunctive filter_groups, cluster_focus,
        # or strand must enforce pre-decode filtering and cap BEFORE BAM tag decoding and never cache
        # oversized or capped direct cohorts; disable premature direct admission whenever any supplied
        # restriction requires post-decode qualification or multi-library cached strand lookup
        # (Round 30 M13 / Round 33 H5, M1, M7).
        is_low_mode = getattr(state, "performance", {}).get("effective") == "low"
        low_cap = int(getattr(state, "max_working_reads", 0) or 0)
        low_direct_scope = None
        if (
            is_low_mode
            and low_cap > 0
            and getattr(dataset, "data_type", None) == "bam"
            and not has_qual_pin
            and not has_qual_filter_ids
            and not has_qual_groups_all
            and not has_qual_focus
            and not is_multi_lib_strand
            and (named_scope is not None or bool(active_filter_groups) or exact_focus_pre_ids is not None or bool(strand))
        ):
            from services.read_sets import NO_READS
            pins_direct = set(_current_pins())
            has_pins_direct = bool(pins_direct)
            if exact_focus_pre_ids is not None:
                base_scope = dict(
                    only_ids=frozenset(exact_focus_pre_ids) if exact_focus_pre_ids else frozenset((NO_READS,)),
                    raw_aliases=frozenset(),
                    exact_ids=True,
                )
            else:
                base_scope = dict(named_scope["scope"]) if named_scope is not None else {}
                if active_filter_groups:
                    base_scope["conjunctive_groups"] = [frozenset(str(x) for x in g if x) for g in active_filter_groups]
            base_scope["max_records"] = None if has_pins_direct else low_cap
            base_scope["tier_cap"] = low_cap if has_pins_direct else None
            base_scope["pin_ids"] = pins_direct if has_pins_direct else ()
            if spanning:
                base_scope["spanning_bounds"] = (int(start), int(end))
            if strand:
                base_scope["required_strand"] = strand
                base_scope["cached_strands"] = strand_calls(state, dataset_id)
            low_direct_scope = base_scope
        if named_scope is not None:
            methyl_cache_key = methyl_cache_key + (('named', named_scope['digest']),)
            server_timings["direct_named_ids"] = float(len(named_scope['scope']['only_ids']))

        def load_current_span():
            return load_direct_reads_for_dataset(
                state, dataset, chrom=chrom, start=start, end=end, spanning_only=False,
                include_methylation=include_methylation, ml_threshold=ml_threshold,
                min_fp_quality=min_fp_quality, include_cigar=include_cigar,
                include_mismatches=query_bool(include_mismatches, True),
                detail_view=(viewport_start, viewport_end) if viewport_start is not None and viewport_end is not None else (start, end),
                hide_terminal_gaps=hide_terminal_gaps, terminal_gap_threshold=terminal_gap_threshold,
                include_layers=include_layers, requested_layers=requested_layers,
                include_layer_qualities=include_layer_qualities, infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                min_footprints=direct_min_footprints, short_terminal_footprint_bp=direct_terminal_bp,
                sv_min_len=min_sv_len, include_sv_seq=include_sv_seq, hide_uncalled=hide_uncalled,
                sample=direct_sample,
            )
        active_direct_scope = low_direct_scope if low_direct_scope is not None else (named_scope['scope'] if named_scope is not None else None)
        if active_direct_scope is not None:
            inner_load = load_current_span

            def load_current_span():
                from services.read_sampling import decode_read_scope, named_decode
                use_named_seek = active_direct_scope.get("only_ids") is not None
                if low_direct_scope is None or (not spanning and not strand):
                    token = decode_read_scope.set(active_direct_scope)
                    named_token = named_decode.set(use_named_seek)
                    try:
                        return list(inner_load())   # a plain list: these are not a sample of the view
                    finally:
                        named_decode.reset(named_token)
                        decode_read_scope.reset(token)
                # Low-memory direct load with spanning=True and/or strand: if an admitted read fails
                # projected visible-call spanning or final strand filtering while cap-rejected
                # candidates remain, exclude ONLY those exact dropped IDs and backfill cleanly
                # (Round 31 M3 / Round 32 M1-M2).
                direct_strand_map = strand_calls(state, dataset_id) if strand else None
                retry_exact_exclude: set[str] = set()
                last_loaded: list[dict] = []
                for _attempt in range(1024):
                    telemetry: dict = {}
                    scope_pass = {
                        **active_direct_scope,
                        "exact_exclude_ids": set(retry_exact_exclude),
                        "_telemetry": telemetry,
                    }
                    token = decode_read_scope.set(scope_pass)
                    named_token = named_decode.set(use_named_seek)
                    try:
                        loaded = list(inner_load())
                    finally:
                        named_decode.reset(named_token)
                        decode_read_scope.reset(token)
                    last_loaded = loaded
                    surviving = list(loaded)
                    if spanning:
                        surviving = [r for r in surviving if _named_row_spans(r, region_width, layer_key)]
                    if strand:
                        surviving = filter_reads_by_strand(surviving, strand, direct_strand_map)
                    if len(surviving) >= low_cap or not telemetry.get("cap_rejected"):
                        return loaded
                    kept_names = {str(r.get("id") or "") for r in surviving}
                    newly_dropped = {
                        n for n in telemetry.get("admitted", ())
                        if n not in kept_names and n not in retry_exact_exclude
                    }
                    if not newly_dropped:
                        return loaded
                    retry_exact_exclude |= newly_dropped
                return last_loaded

        generation = captured_generation if captured_generation is not None else dataset_generation(state, dataset_id)
        # Looked up under the lock that pruning and invalidation hold: another
        # request can evict the entry between a membership test and the read.
        cache_lock, _inflight = _broad_cache_sync(state)
        with cache_lock:
            cached_direct = None if low_direct_scope is not None else state._methylation_cache.get(methyl_cache_key)
            if named_scope is not None and low_direct_scope is None:
                # The whole view decoded already (same options and filters): its rows, and its exact totals.
                full_hit = state._methylation_cache.get(full_cache_key)
                if full_hit is not None:
                    cached_direct, methyl_cache_key, named_scope = full_hit, full_cache_key, None
                    server_timings["direct_named_full_hit"] = 1.0
            containing = None
            edge_candidate = None
            if (cached_direct is None and not include_cigar and not active_consensus
                    and getattr(state, 'performance', {}).get('effective') != 'low'
                    and not quality_filters_for_display_layers(active_quality_filters(state), layer_key) and not circular_chrom_size(state, chrom)
                    and not hide_terminal_gaps and not terminal_gap_threshold
                    and not min_fp_quality and not direct_min_footprints
                    and layer_key is not None and set(layer_key) <= {'nuc', 'tf', 'footprint'}):
                for key, value in list(state._methylation_cache.items()):
                    if (key[:2] == methyl_cache_key[:2] and key[4:] == methyl_cache_key[4:]
                            and key[2] <= start and end <= key[3]):
                        containing = (key[2], value[0])
                        break
                    if (full_working_set and not spanning and not filter_ids and not focus_clusters and not strand
                            and not fill_gap_size and dataset.data_type == 'bam'
                            and len(dataset.logical_paths() if hasattr(dataset, 'logical_paths') else dataset.paths) == 1
                            and not getattr(dataset, 'companion_layers', None)
                            and not getattr(dataset, 'derived_layers', None)
                            and key[:2] == methyl_cache_key[:2] and key[4:] == methyl_cache_key[4:]
                            and key[2] < end and start < key[3]):
                        overlap = min(end, key[3]) - max(start, key[2])
                        if edge_candidate is None or overlap > edge_candidate[0]:
                            edge_candidate = (overlap, key[2], key[3], value[0])
        if containing is not None:
            from services.direct_read_projection import project_direct_reads
            phase_t0 = time.perf_counter()
            projected = project_direct_reads(containing[1], containing[0], start, end)
            if projected is not None:
                cached_direct = (projected, None)
                server_timings['direct_containment_ms'] = phase_ms(phase_t0)
        if cached_direct is None and edge_candidate is not None:
            from services.read_edge_cache import extend_direct_cohort
            from services.read_stream import decoded_read_sink
            phase_t0 = time.perf_counter()
            sink_token = decoded_read_sink.set(None)
            try:
                extension = extend_direct_cohort(edge_candidate[3], edge_candidate[1], edge_candidate[2],
                                                 start, end, load_current_span)
            finally:
                decoded_read_sink.reset(sink_token)
            if extension is not None and dataset_generation(state, dataset_id) == generation and state.get_dataset(dataset_id) is dataset:
                extended_reads, edge_ranges = extension
                cached_direct = (extended_reads, None)
                _store_direct_reads_cache(
                    state._methylation_cache, methyl_cache_key, cached_direct,
                    state=state, lock=cache_lock,
                    check_valid=lambda: dataset_generation(state, dataset_id) == generation and state.get_dataset(dataset_id) is dataset,
                    lifted=lifted_dataset,
                )
                server_timings['direct_edge_load_ms'] = phase_ms(phase_t0)
                server_timings['direct_edge_bases'] = sum(b - a for a, b in edge_ranges)
                server_timings['direct_reused_span_bases'] = region_width - sum(b - a for a, b in edge_ranges)
        if cached_direct is not None:
            all_reads, loader_spanning_ids = cached_direct
            server_timings["direct_cache_hit"] = 1.0
            log_read_diagnostic(f"  Using cached methylation/CIGAR data: {len(all_reads)} reads")
        else:
            phase_t0 = time.perf_counter()
            from services.read_stream import read_sink, decoded_read_sink
            from services.working_sets import _derived_layer_paths_for_request
            stream = read_sink.get()
            stream_safe = (stream is not None and full_working_set
                and getattr(state, 'performance', {}).get('effective') != 'low'
                and dataset.data_type == 'bam'
                and len(dataset.logical_paths() if hasattr(dataset, 'logical_paths') else dataset.paths) == 1
                and not spanning and not filter_ids and not focus_clusters and not strand
                and not active_consensus
                and not quality_filters_for_display_layers(active_quality_filters(state), layer_key)
                and not circular_chrom_size(state, chrom) and not include_cigar
                and not hide_terminal_gaps and not terminal_gap_threshold
                and not min_fp_quality and not direct_min_footprints and not fill_gap_size
                and not _derived_layer_paths_for_request(dataset, layer_key))
            if stream_safe and max_reads > 0:
                from services.read_sampling import estimate_dataset_reads
                estimate = estimate_dataset_reads(state, dataset, chrom, start, end)
                # A capped display must not receive a million temporary rows
                # merely to discard most of them at the completion record.
                stream_safe = estimate is not None and estimate <= max_reads * 1.05
            sink_token = decoded_read_sink.set(stream if stream_safe else None)
            try:
                all_reads = load_current_span()
            finally:
                decoded_read_sink.reset(sink_token)
            server_timings["direct_load_ms"] = phase_ms(phase_t0)
            # With terminal gaps hidden a read's intervals start at its first
            # footprint, so they can't tell whether it spans the view. BAM reads
            # carry their alignment bounds; for the others (BigBed), the loaders'
            # own alignment-extent check says which ones span.
            loader_spanning_ids = None
            if hide_terminal_gaps and any(not _has_alignment_bounds(read) for read in all_reads):
                loader_spanning_ids = {
                    read.get("id") for read in load_direct_reads_for_dataset(
                        state, dataset, chrom=chrom, start=start, end=end, spanning_only=True,
                        include_methylation=False, ml_threshold=ml_threshold, min_fp_quality=min_fp_quality,
                        include_cigar=False, hide_terminal_gaps=hide_terminal_gaps,
                        terminal_gap_threshold=terminal_gap_threshold, include_layers=False,
                        requested_layers=None, include_layer_qualities=False,
                        infer_legacy_layers=False, legacy_nuc_min_size=legacy_nuc_min_size,
                        include_duplicates=include_duplicates, include_qcfail=include_qcfail, min_footprints=direct_min_footprints,
                        short_terminal_footprint_bp=direct_terminal_bp, hide_uncalled=hide_uncalled,
                    )
                }

            from services.background_work import checkpoint
            checkpoint()
            # Loaded for a source since replaced under the same ID, or Low-memory capped/scoped
            # direct load: never cache oversized/scoped cohorts in Low memory (Round 30 M13).
            skip_direct_cache = (
                low_direct_scope is not None
                or (is_low_mode and (bool(active_filter_groups) or (low_cap > 0 and len(all_reads) > low_cap)))
            )
            if not skip_direct_cache:
                cache_lock, _inflight = _broad_cache_sync(state)
                _store_direct_reads_cache(
                    state._methylation_cache, methyl_cache_key,
                    (all_reads, loader_spanning_ids),
                    state=state, lock=cache_lock,
                    check_valid=lambda: (
                        dataset_generation(state, dataset_id) == generation
                        and state.get_dataset(dataset_id) is dataset
                        and not (
                            getattr(state, "performance", {}).get("effective") == "low"
                            and int(getattr(state, "max_working_reads", 0) or 0) > 0
                            and len(all_reads) > int(getattr(state, "max_working_reads", 0) or 0)
                        )
                    ),
                    lifted=lifted_dataset,
                )
            log_read_diagnostic(f"  Loaded methylation data: {len(all_reads)} reads ({'uncached' if skip_direct_cache else 'cached'})")

        from services.read_sampling import sampling_info
        sampling_reads = all_reads
        # The quality gates the working-set path applies (cached reads stay raw), after the scan overlay.
        all_reads = apply_quality_filters_to_reads(
            scan_overlay_before_filters(state, dataset_id, chrom, start, end, all_reads),
            quality_filters_for_display_layers(active_quality_filters(state), layer_key),
        )

        if lifted_dataset:
            # Prepare molecule properties before strand, spanning, IDs and caps.
            all_reads = apply_min_footprint_filter(filter_lift_hap(all_reads, lift_hap), dataset, min_footprints)
            for r in all_reads:
                # The molecule's strand (read_strand._lifted_strand): also on a record with no marks of its own.
                call = cached_read_strand(r, calls)
                explicit = r.get("strand") in ("CT", "GA", ".") and not r.get("_fiberbrowser_inferred_strand")
                if call and not explicit:
                    r["strand"], r["_fiberbrowser_inferred_strand"] = call, True
        if strand:
            # A one-strand panel's counts are that strand's reads.
            all_reads = filter_reads_by_strand(all_reads, strand, calls)
        view_wraps = bool(circular_chrom_size(state, chrom)) and circular_region_wraps(
            start, end, circular_chrom_size(state, chrom))

        def spans(read):
            if read.get("live_lift"):
                return is_read_spanning(read, region_width)
            # A wrapped circular view's coordinates aren't the alignment's: its
            # merged intervals decide, as before.
            if view_wraps:
                return is_read_spanning(read, region_width)
            wrapped = alignment_spans_cover(read, start, end)
            if wrapped is not None:
                # An origin-spanning read's parts, projected into this window.
                return wrapped
            if _has_alignment_bounds(read):
                return int(read["reference_start"]) <= start and int(read["reference_end"]) >= end
            if loader_spanning_ids is not None:
                return read.get("id") in loader_spanning_ids
            return is_read_spanning(read, region_width)

        total_overlapping = len(all_reads)
        total_spanning = sum(1 for read in all_reads if spans(read))
        direct_sampling = sampling_info(sampling_reads, start, end, total_overlapping, total_spanning)
        if lifted_dataset and direct_sampling:
            from services.lift.reads import scoped_sampling_info
            direct_sampling = scoped_sampling_info(direct_sampling)
            total_overlapping, total_spanning = direct_sampling['total'], direct_sampling['total_spanning']
        reads_to_sample = [
            read
            for read in all_reads
            if not spanning or spans(read)
        ]
        # A sampled load (Low memory) counts its loaded reads that pass the filters, as the
        # sampled working-set path does; working_sampling carries the view's alignments
        # (the panel's "N of M reads (sampled)"). It used to put the view's unfiltered
        # alignment count here, so a filter that hid every read still looked non-empty.
        total_in_scope = len(reads_to_sample)

        if fill_gap_size and fill_gap_size > 0:
            reads_to_sample = [fill_small_gaps_in_read(read, fill_gap_size) for read in reads_to_sample]

        if filter_ids:
            filter_id_set = parse_csv_set(filter_ids)
            if exact_filter_ids:
                from services.read_selection import read_id_keys
                reads_to_sample = [dict(r) for r in reads_to_sample if bool(read_id_keys(r) & filter_id_set)]
            else:
                from services.read_selection import filter_reads_by_ordinary_id_set
                reads_to_sample = filter_reads_by_ordinary_id_set(reads_to_sample, filter_id_set)
            log_read_diagnostic(f"  Filter IDs (special path): {len(filter_id_set)} -> {len(reads_to_sample)} reads")
            if named_order_applies(dataset, filter_ids):
                reads_to_sample = named_display_order(reads_to_sample)
            if named_request:
                # A load naming its reads counts those reads (as the working-set path's named load does), whether
                # the whole view was decoded already or only the named records.
                if exact_filter_ids:
                    from services.read_selection import read_id_keys
                    named_rows = [dict(r) for r in all_reads if bool(read_id_keys(r) & filter_id_set)]
                else:
                    from services.read_selection import filter_reads_by_ordinary_id_set
                    named_rows = filter_reads_by_ordinary_id_set(all_reads, filter_id_set)
                total_overlapping = len(named_rows)
                total_spanning = sum(1 for read in named_rows if spans(read))
                total_in_scope = total_spanning if spanning else total_overlapping
        if active_filter_groups:
            from services.read_selection import compile_filter_groups, read_matches_compiled_groups
            compiled_direct_groups = compile_filter_groups(active_filter_groups)
            reads_to_sample = [r for r in reads_to_sample if read_matches_compiled_groups(r, compiled_direct_groups)]
            named_rows = [r for r in all_reads if read_matches_compiled_groups(r, compiled_direct_groups)]
            total_overlapping = len(named_rows)
            total_spanning = sum(1 for read in named_rows if spans(read))
            total_in_scope = total_spanning if spanning else total_overlapping

        if focus_clusters and cluster_assignments:
            # A focused cluster shows (and profiles) its own reads only, with consistent focused totals
            # across Standard and Low modes (Round 34 L1).
            reads_to_sample = filter_reads_by_cluster_focus(reads_to_sample, cluster_assignments, focus_clusters)
            focused_rows = filter_reads_by_cluster_focus(all_reads, cluster_assignments, focus_clusters)
            if filter_ids:
                if exact_filter_ids:
                    from services.read_selection import read_id_keys
                    focused_rows = [r for r in focused_rows if bool(read_id_keys(r) & filter_id_set)]
                else:
                    from services.read_selection import filter_reads_by_ordinary_id_set
                    focused_rows = filter_reads_by_ordinary_id_set(focused_rows, filter_id_set)
            if active_filter_groups:
                from services.read_selection import compile_filter_groups, read_matches_compiled_groups
                compiled_fg_focus = compile_filter_groups(active_filter_groups)
                focused_rows = [r for r in focused_rows if read_matches_compiled_groups(r, compiled_fg_focus)]
            total_overlapping = len(focused_rows)
            total_spanning = sum(1 for read in focused_rows if spans(read))
            total_in_scope = total_spanning if spanning else total_overlapping

        cap = int(getattr(state, "max_working_reads", 0) or 0)
        if cap > 0 and len(reads_to_sample) > cap and (not filter_ids or getattr(state, "performance", {}).get("effective") == "low"):
            from services.working_sets import cap_working_reads_preserving_pins
            reads_to_sample = cap_working_reads_preserving_pins(reads_to_sample, cap, seed=f"{sample_seed}:working_set:{dataset_id}:{chrom}")
        working_count = len(reads_to_sample)
        direct_projection = None
        if active_consensus and reads_to_sample:
            direct_projection = project_consensus_working_set(state, dataset_id, chrom, start, end,
                WorkingSet(reads_to_sample, total_overlapping, total_spanning, chrom, start, end))
            reads_to_sample = direct_projection.reads
        metaprofile = None
        metaprofile_read_count = 0
        if include_metaprofile:
            phase_t0 = time.perf_counter()
            metaprofile, metaprofile_read_count = compact_metaprofile_for_reads(
                reads_to_sample,
                region_width=region_width,
                requested_layers=requested_metaprofile_layers,
                profile_max_reads=profile_max_reads,
            )
            server_timings["metaprofile_ms"] = phase_ms(phase_t0)
        phase_t0 = time.perf_counter()
        display_reads = sample_compact_reads_for_display(
            reads_to_sample,
            max_reads,
            region_width,
            sample_by_coverage,
        )
        display_reads = apply_consensus_display_overlays(
            state,
            dataset_id,
            chrom,
            start,
            end,
            display_reads,
            total_overlapping=total_overlapping,
            total_spanning=total_spanning,
            projection_source=direct_projection,
            layer_key=layer_key,
        )
        server_timings["display_sample_ms"] = phase_ms(phase_t0)
        has_methylation = compact_reads_have_methylation(display_reads)

        elapsed = time.time() - t0
        log_read_request(
            f"  /api/reads/compact (methylation path): {len(display_reads)} display "
            f"(from {working_count} working, {total_in_scope} in-scope, "
            f"{total_spanning} spanning) in {elapsed:.3f}s",
            elapsed,
        )

        # A named load's SV summary: kept per view and reads, and deferred when asked (as on the working-set path).
        direct_sv_reads = None if view_wraps else reads_to_sample
        direct_sv, direct_sv_deferred = None, False
        if named_request and include_sv_summary and direct_sv_reads is not None and not active_consensus:
            # The panel's Hide read leaves the summary before it is counted and kept (merge audit 63 3.1.4 merge #1,
            # on the 3.1.5 direct named path too; the memo's key digests the counted reads).
            _hidden = _SV_SUMMARY_HIDDEN.get()
            if _hidden:
                from services.state_rules_runtime import _row_hidden
                direct_sv_reads = [r for r in direct_sv_reads if not _row_hidden(r, _hidden)]
            defer = defer_sv_summary and len(direct_sv_reads) >= NAMED_SV_DEFER_MIN_READS
            direct_sv, sv_memo_hit = named_sv_summary(
                state, ('direct', full_cache_key, int(min_sv_len), repr(sv_conflict_options), strand,
                        tuple(sorted(map(str, focus_clusters or ()))),
                        repr(quality_filters_for_display_layers(active_quality_filters(state), layer_key))),
                direct_sv_reads,
                None if defer else (lambda: sv_summary_for_reads(direct_sv_reads, start, end, min_sv_len, scope="all",
                                                                 chrom=chrom, conflict_options=sv_conflict_options)))
            if sv_memo_hit:
                server_timings["named_sv_memo_hit"] = 1.0
            direct_sv_deferred = defer and not sv_memo_hit
            direct_sv_reads = None
        from services.read_binary import binary_read_context
        if display_reads and not binary_read_context.get():
            from services.read_columns import has_columns, plain
            display_reads = [plain(r) if has_columns(r) else r for r in display_reads]
        payload = _attach_sv(compact_reads_response_payload(
            multi_library=len(dataset.logical_paths() if hasattr(dataset, "logical_paths") else (getattr(dataset, "paths", None) or ())) > 1,
            display_reads=display_reads,
            width=region_width,
            dataset_id=dataset_id,
            dataset_label=dataset.label,
            dataset_color=dataset.color,
            working_count=working_count,
            total_in_scope=total_in_scope,
            total_spanning=total_spanning,
            total_overlapping=total_overlapping,
            has_methylation=has_methylation,
            available_layers=available_layers_for_response(
                dataset,
                compact_reads_available_layers(display_reads),
            ),
            sample_seed=sample_seed,
            warning=bam_warning,
            server_elapsed_ms=elapsed * 1000,
            server_timings=server_timings,
            metaprofile=metaprofile,
            metaprofile_read_count=metaprofile_read_count,
            profile_max_reads=profile_max_reads if include_metaprofile else None,
        ), summary_reads=direct_sv_reads, chrom=chrom, start=start, end=end,
            min_sv_len=min_sv_len, include_summary=include_sv_summary,
            scope="loaded" if direct_sampling else _sv_summary_scope(state, len(reads_to_sample)),
            conflict_options=sv_conflict_options, precomputed=direct_sv)
        if direct_sv_deferred:
            payload["sv_summary_deferred"] = True
        from services.read_binary import binary_read_context
        if binary_read_context.get():
            payload['_region_reuse_safe'] = (
                not quality_filters_for_display_layers(active_quality_filters(state), layer_key) and not active_consensus
                and not circular_chrom_size(state, chrom)
                and layer_key is not None and set(layer_key) <= {'nuc', 'tf', 'footprint'}
                # The client re-projects from intervals only: live-lift geometry would be left unshifted.
                and not lifted_dataset
            )
        if direct_sampling:
            payload['working_sampling'] = direct_sampling
        return payload

    filter_id_set = None
    if filter_ids:
        filter_id_set = parse_csv_set(filter_ids)
        log_read_diagnostic(f"  Filter IDs: {len(filter_id_set)} base IDs provided")
    named_key = None   # a named load's view key (named_rows_key): its SV summary is kept with it

    effective_min_footprints = (
        int(min_footprints or 0)
        if getattr(dataset, "available_layers", {}).get("footprint", True)
        else 0
    )
    # Read filters (IDs, cluster focus, strand) need the full working set before sampling.
    use_broad_cache = filter_id_set or active_filter_groups or (focus_clusters and cluster_assignments) or strand or lifted_dataset
    metaprofile = None
    metaprofile_read_count = 0

    # The working set an active consensus run was already projected onto, if any.
    projection_source = None
    if use_broad_cache:
        display_quality_filters = quality_filters_for_display_layers(
            active_quality_filters(state),
            layer_key,
        )
        phase_t0 = time.perf_counter()
        broad_reads, broad_key = find_broad_cache_entry(
            state,
            dataset_id,
            chrom,
            start,
            end,
            include_methylation,
            layer_key,
            time.time(),
            include_layer_qualities=include_layer_qualities,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=effective_min_footprints,
            hide_uncalled=hide_uncalled,
        )
        server_timings["broad_cache_lookup_ms"] = phase_ms(phase_t0)
        if lifted_dataset or active_filter_groups or int(getattr(state, "max_working_reads", 0) or 0) > 0:
            # The shared builder reuses this broad cache itself, with the
            # display/sample identity, filters, conjunctive groups and working cap on every hit (Round 24 M2/M3).
            broad_reads, broad_key = None, None
        viewport_offset = start - broad_key[2] if broad_key else 0

        if broad_reads is None:
            log_read_diagnostic("  No broad cache available, using working set")
            phase_t0 = time.perf_counter()
            from services.lift.reads import lift_display_hap
            # A request naming its reads on a BAM decodes only those records (named_decode_scope; the build's
            # scoped-analysis path: the others are passed over on their names), and keeps them per view and options
            # (NamedRows) so a later request naming reads decoded already (a hide/show of clusters) decodes nothing.
            # Unresolved native qualified IDs disable raw QNAME decoding in _build_working_set while retaining
            # selected_analysis counting semantics. When cluster_focus is active, intersect/push exact focus
            # identities before loading & capping so Low-memory caps never drop focused members (Round 33 M7).
            from services.read_sets import NO_READS
            ws_filter_groups = active_filter_groups
            ws_exact_ids = exact_filter_ids
            ws_request_ids: Optional[list[str]] = list(filter_id_set) if filter_id_set is not None else None
            if focus_active:
                if exact_focus_pre_ids is not None:
                    ws_request_ids = sorted(exact_focus_pre_ids) if exact_focus_pre_ids else [NO_READS]
                    ws_exact_ids = True
                    ws_filter_groups = None
                elif not focus_id_set:
                    ws_request_ids = [NO_READS]
                    ws_exact_ids = True
                    ws_filter_groups = None
                elif ws_request_ids is None and not ws_filter_groups:
                    ws_request_ids = sorted(focus_id_set)
                    ws_exact_ids = True
                else:
                    ws_filter_groups = [*(ws_filter_groups or ()), frozenset(focus_id_set)]
            # Bypass named_rows_working_set when capped strand pre-filtering is active so strand-filtered
            # builds never mark other-strand IDs as decoded in the unstranded named-row cache (Round 34 M2).
            capped_strand_active = bool(strand and int(getattr(state, "max_working_reads", 0) or 0) > 0)
            named = (
                not focus_active
                and not capped_strand_active
                and filter_id_set is not None
                and not exact_filter_ids
                and named_decode_scope(dataset, filter_ids) is not None
            )
            named_counts = named or focus_active or (filter_id_set is not None and named_order_applies(dataset, filter_ids))
            # When uncapped on non-circular views, cache all overlapping named rows
            # (spanning=False) along with each row's pre-quality spanning status so
            # toggling All reads <-> Full-length filters in memory with exact totals
            # even when display quality filters are active.
            share_spanning_named = (
                named
                and int(getattr(state, "max_working_reads", 0) or 0) == 0
                and not circular_chrom_size(state, chrom)
                and isinstance(query, AnalysisReadQuery)
            )

            def build(ids):
                from services.scoped_read_analysis import selected_analysis
                from services.read_sampling import named_decode
                sel_tok = selected_analysis.set(True) if named_counts else None
                dec_tok = named_decode.set(True) if named else None
                # A lifted panel's haplotype rule applies inside the build, before its working-read cap.
                try:
                    from services.working_sets import display_layers_only, preserving_conjunctive_filter_groups, requiring_read_strand
                    only = display_layers_only.set(True)  # a wildcard filter loads no layers the view didn't ask for
                    # Whenever a working-set cap is active (Low memory or explicit max_working_reads),
                    # enforce strand before consuming cap slots (Round 31 M1 / Round 33 H5 & H6).
                    capped_strand = strand if int(getattr(state, "max_working_reads", 0) or 0) > 0 else None
                    try:
                        with lift_display_hap(lift_hap), preserving_conjunctive_filter_groups(ws_filter_groups), requiring_read_strand(capped_strand):
                            build_kwargs = dict(
                                read_ids=ids,
                                include_layer_qualities=include_layer_qualities,
                                quality_filters=display_quality_filters,
                                exact_read_ids=ws_exact_ids,
                            )
                            if share_spanning_named:
                                build_kwargs["spanning"] = False
                            return query.build_working_set(
                                state,
                                dataset_id,
                                **build_kwargs,
                            )
                    finally:
                        display_layers_only.reset(only)
                finally:
                    if dec_tok is not None:
                        named_decode.reset(dec_tok)
                    if sel_tok is not None:
                        selected_analysis.reset(sel_tok)

            if named:
                named_key = named_rows_key(state, dataset_id, chrom, start, end,
                    ignore_spanning=share_spanning_named,
                    spanning=(False if share_spanning_named else spanning),
                    layer_key=layer_key, include_methylation=include_methylation,
                    include_layer_qualities=include_layer_qualities, infer_legacy_layers=infer_legacy_layers,
                    legacy_nuc_min_size=legacy_nuc_min_size, min_footprints=effective_min_footprints,
                    hide_uncalled=hide_uncalled, quality_filters=display_quality_filters)
                working_set, decoded_now = named_rows_working_set(
                    state, named_key, filter_id_set, build, chrom, start, end,
                    layer_key=layer_key,
                    prefiltered_spanning=(bool(spanning) and not share_spanning_named),
                )
                server_timings["named_ids"] = float(len(filter_id_set))
                server_timings["named_decoded_ids"] = float(decoded_now)
            else:
                working_set = build(ws_request_ids)
            server_timings["working_set_ms"] = phase_ms(phase_t0)
            # BrowserState.build_working_set projects an active run; the filtered
            # subsets below keep its rows (and so its projection).
            projection_source = working_set
            reads_to_sample = working_set.reads
            # Defense in depth for custom BrowserState implementations. The
            # important ordering guarantee is that the same IDs were already
            # supplied to build_working_set, before any backend cap.
            if filter_id_set:
                if exact_filter_ids:
                    from services.read_selection import read_id_keys
                    reads_to_sample = [dict(r) for r in reads_to_sample if bool(read_id_keys(r) & filter_id_set)]
                else:
                    from services.read_selection import filter_reads_by_ordinary_id_set
                    reads_to_sample = filter_reads_by_ordinary_id_set(reads_to_sample, filter_id_set)
            if active_filter_groups:
                from services.read_selection import compile_filter_groups, read_matches_compiled_groups
                compiled_ws_groups = compile_filter_groups(active_filter_groups)
                reads_to_sample = [r for r in reads_to_sample if read_matches_compiled_groups(r, compiled_ws_groups)]
            named_spans_map = getattr(working_set, "_named_row_spans_map", None) or getattr(working_set, "_pre_qf_spans", None) or {}

            def _named_spans(row: dict) -> bool:
                ident = _row_identity(row)
                if ident in named_spans_map:
                    return named_spans_map[ident]
                return _named_row_spans(row, region_width, layer_key)

            total_overlapping, total_spanning = working_set.total_overlapping, working_set.total_spanning
            if strand:
                stranded = filter_reads_by_strand(reads_to_sample, strand, calls)
                if share_spanning_named:
                    total_overlapping = len(stranded)
                    total_spanning = sum(1 for r in stranded if _named_spans(r))
                elif spanning and (named or named_spans_map):
                    # Prefiltered spanning load: keep overlapping count scaled by strand while counting all surviving spanning rows.
                    total_overlapping = strand_totals(
                        working_set.reads, stranded, working_set.total_overlapping, end - start
                    )[0]
                    total_spanning = len(stranded)
                elif named_spans_map:
                    total_overlapping = len(stranded)
                    total_spanning = sum(1 for r in stranded if _named_spans(r))
                else:
                    total_overlapping, total_spanning = strand_totals(
                        working_set.reads, stranded, working_set.total_overlapping, end - start)
                reads_to_sample = stranded
            if lifted_dataset:
                one_hap = filter_lift_hap(reads_to_sample, lift_hap)
                if share_spanning_named:
                    total_overlapping = len(one_hap)
                    total_spanning = sum(1 for r in one_hap if _named_spans(r))
                elif spanning:
                    total_overlapping = strand_totals(
                        reads_to_sample, one_hap, total_overlapping, end - start
                    )[0]
                    total_spanning = len(one_hap)
                elif named_spans_map:
                    total_overlapping = len(one_hap)
                    total_spanning = sum(1 for r in one_hap if _named_spans(r))
                else:
                    total_overlapping, total_spanning = strand_totals(
                        reads_to_sample, one_hap, total_overlapping, end - start)
                reads_to_sample = one_hap
            if share_spanning_named and spanning:
                reads_to_sample = [r for r in reads_to_sample if _named_spans(r)]
            if focus_clusters and cluster_assignments:
                pre_focus_reads = reads_to_sample
                reads_to_sample = filter_reads_by_cluster_focus(
                    reads_to_sample,
                    cluster_assignments,
                    focus_clusters,
                )
                if len(reads_to_sample) != len(pre_focus_reads):
                    total_overlapping = len(reads_to_sample)
                    total_spanning = sum(1 for r in reads_to_sample if _named_spans(r))
            if named_order_applies(dataset, filter_ids):
                reads_to_sample = named_display_order(reads_to_sample)
            sampling_metadata = getattr(working_set, "sampling", None)
            working_set = WorkingSet(
                reads_to_sample,
                total_overlapping,
                total_spanning,
                chrom,
                start,
                end,
            )
            working_set.sampling = sampling_metadata
        else:
            server_timings["broad_cache_hit"] = 1.0
            phase_t0 = time.perf_counter()
            def matches_cluster(read) -> bool:
                if not focus_clusters:
                    return True
                return cluster_assignments.get(cohort_read_id(read)) in focus_clusters

            reads_to_sample = []
            named_counts = named_order_applies(dataset, filter_ids)
            total_overlapping_in_viewport = 0
            total_in_viewport = 0
            total_spanning_in_viewport = 0
            from services.read_selection import ordinary_filter_aliases, read_id_keys, read_matches_ordinary_filter
            broad_ord_aliases = ordinary_filter_aliases(filter_id_set) if (filter_id_set and not exact_filter_ids) else None
            # Tables-mode scans' layers before the quality filters (as the working set does), so the display
            # post-pass over this window is a no-op and never restores a filtered mark.
            scan_overlay = None
            if state.__dict__.get('scan_registry'):
                from services.scan.overlay import prepare_scan_overlay
                scan_overlay = prepare_scan_overlay(state, dataset_id, chrom, start, end)
            for read in iter_broad_reads_overlapping_viewport(
                state,
                broad_reads,
                viewport_offset,
                viewport_offset + region_width,
            ):
                adjusted_read, is_spanning = project_broad_read_to_viewport(
                    read,
                    viewport_offset=viewport_offset,
                    region_width=region_width,
                    include_methylation=include_methylation,
                    layer_key=layer_key,
                    include_layer_qualities=include_layer_qualities,
                )
                if adjusted_read is None:
                    continue
                # The scan overlay and quality filters before any count: a read the filters drop is not in the
                # totals, as in a cold load's working set (3.1.5 integration audit r2 #6).
                if scan_overlay is not None:
                    adjusted_read = scan_overlay(adjusted_read)
                if display_quality_filters and quality_filters_apply_to(adjusted_read):
                    adjusted_read = apply_quality_filters(adjusted_read, display_quality_filters)
                    if adjusted_read is None:
                        continue

                # A one-strand panel's counts are that strand's reads.
                if strand and cached_read_strand(read, calls) != strand:
                    continue
                if lifted_dataset and not filter_lift_hap([read], lift_hap):
                    continue
                # A load naming its reads counts those reads (as a named decode does).
                if filter_id_set:
                    if exact_filter_ids:
                        matches_fid = bool(read_id_keys(read) & filter_id_set)
                    else:
                        matches_fid = read_matches_ordinary_filter(read, filter_id_set, raw_aliases=broad_ord_aliases)
                else:
                    matches_fid = True
                if named_counts and not matches_fid:
                    continue
                if focus_active and not matches_cluster(read):
                    continue

                total_overlapping_in_viewport += 1
                if is_spanning:
                    total_spanning_in_viewport += 1

                if spanning and not is_spanning:
                    continue

                total_in_viewport += 1
                if filter_id_set and not matches_fid:
                    continue

                if not matches_cluster(read):
                    continue

                reads_to_sample.append(adjusted_read)

            filter_desc = []
            if filter_id_set:
                filter_desc.append(f"filter_ids={len(filter_id_set)}")
            if focus_clusters:
                filter_desc.append(f"clusters={focus_clusters}")
            if min_footprints > 0:
                filter_desc.append(f"min_fp={min_footprints}")
            log_read_diagnostic(
                f"  Filtered from broad cache ({', '.join(filter_desc)}): "
                f"{total_in_viewport} in-scope -> {len(reads_to_sample)} reads"
            )

            if named_counts:
                reads_to_sample = named_display_order(reads_to_sample)
            working_set = WorkingSet(
                reads_to_sample,
                total_overlapping_in_viewport,
                total_spanning_in_viewport,
                chrom,
                start,
                end,
            )
            server_timings["broad_filter_ms"] = phase_ms(phase_t0)
        if active_consensus:
            working_set=project_consensus_working_set(state,dataset_id,chrom,start,end,working_set,
                projection_source=projection_source)
        working_count = len(working_set.reads)
        if include_metaprofile:
            phase_t0 = time.perf_counter()
            metaprofile, metaprofile_read_count = compact_metaprofile_for_reads(
                working_set.reads,
                region_width=region_width,
                requested_layers=requested_metaprofile_layers,
                profile_max_reads=profile_max_reads,
            )
            server_timings["metaprofile_ms"] = phase_ms(phase_t0)
        phase_t0 = time.perf_counter()
        display_reads = sample_compact_reads_for_display(
            working_set.reads,
            max_reads,
            region_width,
            sample_by_coverage,
        )
        server_timings["display_sample_ms"] = phase_ms(phase_t0)
    else:
        phase_t0 = time.perf_counter()
        projection_max_reads = int(max_reads or 0)
        max_working_cap = int(getattr(state, "max_working_reads", 0) or 0)
        can_sample_before_projection = (
            hasattr(state, "_broad_cache")
            and not (active_consensus and include_metaprofile)
            and hasattr(state, "_broad_cache_max")
            and not quality_filters_require_full_projection(active_quality_filters(state))
            and not fill_gap_size
            and projection_max_reads is not None
            and int(projection_max_reads or 0) >= 0
            and not max_working_cap
        )
        if can_sample_before_projection:
            display_quality_filters = quality_filters_for_display_layers(
                active_quality_filters(state),
                layer_key,
            )
            working_set, working_count = build_sampled_display_working_set(
                state,
                dataset_id,
                chrom,
                start,
                end,
                max_reads=projection_max_reads,
                spanning=spanning,
                min_footprints=min_footprints,
                hide_uncalled=hide_uncalled,
                include_methylation=include_methylation,
                include_layers=include_layers,
                requested_layers=requested_layers,
                include_layer_qualities=include_layer_qualities,
                build_bam_reads=display_bam_loader(state, build_direct_bam_reads),
                build_bigbed_reads=lambda *args, **kwargs: build_direct_bigbed_reads(
                    *args, **{'short_terminal_footprint_bp': short_terminal_footprint_bp_for(state), **kwargs}),
                load_bigbed_marks=load_direct_bigbed_marks,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                quality_filters=display_quality_filters,
                profile_max_reads=profile_max_reads if include_metaprofile else 0,
                profile_requested_layers=requested_metaprofile_layers if include_metaprofile else None,
                timings=server_timings,
                sv_min_len=min_sv_len if include_sv_summary else None,
                sv_conflict_options=sv_conflict_options,
                full_working_set=full_working_set,
                # (Hide read for the hub's SV feed: left out of the summary before display sampling, Codex 32 r3 #2)
                sv_hidden=_SV_SUMMARY_HIDDEN.get(),
            )
            server_timings["display_working_set_ms"] = phase_ms(phase_t0)
            if include_metaprofile:
                metaprofile = getattr(working_set, "profile_metaprofile", None)
                metaprofile_read_count = getattr(working_set, "profile_read_count", 0)
                server_timings["metaprofile_ms"] = 0.0
            phase_t0 = time.perf_counter()
            display_reads = sample_compact_reads_for_display(
                working_set.reads,
                max_reads,
                region_width,
                sample_by_coverage,
            )
            server_timings["display_sort_ms"] = phase_ms(phase_t0)
        else:
            working_set = query.build_working_set(
                state,
                dataset_id,
                include_layer_qualities=include_layer_qualities,
            )
            server_timings["working_set_ms"] = phase_ms(phase_t0)
            working_count = len(working_set.reads)
            if include_metaprofile:
                phase_t0 = time.perf_counter()
                metaprofile, metaprofile_read_count = compact_metaprofile_for_reads(
                    working_set.reads,
                    region_width=region_width,
                    requested_layers=requested_metaprofile_layers,
                    profile_max_reads=profile_max_reads,
                )
                server_timings["metaprofile_ms"] = phase_ms(phase_t0)
            phase_t0 = time.perf_counter()
            display_reads = sample_compact_reads_for_display(
                working_set.reads,
                max_reads,
                region_width,
                sample_by_coverage,
            )
            server_timings["display_sample_ms"] = phase_ms(phase_t0)

    display_reads = apply_consensus_display_overlays(
        state,
        dataset_id,
        chrom,
        start,
        end,
        display_reads,
        total_overlapping=working_set.total_overlapping,
        total_spanning=working_set.total_spanning,
        # Projected already on every path but the sampled display set's.
        projection_source=working_set,
        layer_key=layer_key,
    )

    if fill_gap_size and fill_gap_size > 0:
        phase_t0 = time.perf_counter()
        display_reads = [fill_small_gaps_in_read(read, fill_gap_size) for read in display_reads]
        display_reads = sort_compact_reads_for_display(display_reads)
        server_timings["fill_gaps_ms"] = phase_ms(phase_t0)

    has_methylation = compact_reads_have_methylation(display_reads)
    available_annotation_layers = compact_reads_available_layers(display_reads)

    elapsed = time.time() - t0
    log_read_request(
        f"  /api/reads/compact: {len(display_reads)} display "
        f"(from {working_count} working, {working_set.total_overlapping} in-scope, "
        f"{working_set.total_spanning} spanning) in {elapsed:.3f}s",
        elapsed,
    )

    sv_wraps = bool(circular_chrom_size(state, chrom)) and circular_region_wraps(
        start, end, circular_chrom_size(state, chrom))
    precomputed_sv = getattr(working_set, "sv_summary", None)
    sv_summary_reads = None if (sv_wraps or hasattr(working_set, "sv_summary")) else working_set.reads
    sampling = getattr(working_set, "sampling", None)
    if sampling and isinstance(precomputed_sv, dict):
        # Counted in the sampled reads: the SV band says "in loaded reads"
        # (the SV split, and plugin packs' insertion views, count every alignment).
        precomputed_sv = {**precomputed_sv, "scope": "loaded"}
    if sampling:
        log_read_request(f"  /api/reads/compact: sampled {sampling['kept']:,} of {sampling['total']:,} reads "
                         f"(level {sampling['level']})", elapsed)
    sv_deferred = False
    if named_key is not None and sv_summary_reads is not None and include_sv_summary and not sv_wraps:
        sv_scope = _sv_summary_scope(state, working_count)
        # The panel's Hide read leaves the summary before it is counted, as _attach_sv does for every other load (the
        # memo's reads are the counted ones, so the hidden set is in its key; merge audit 63, 3.1.4 merge #1).
        _hidden = _SV_SUMMARY_HIDDEN.get()
        if _hidden:
            from services.state_rules_runtime import _row_hidden
            sv_summary_reads = [r for r in sv_summary_reads if not _row_hidden(r, _hidden)]
        # A large named load asked to (defer_sv_summary: the browser's read track) answers without its SV summary
        # when it is not kept yet; the summary of the same reads follows (sv_summary_only), so the reads draw first.
        defer = defer_sv_summary and len(sv_summary_reads) >= NAMED_SV_DEFER_MIN_READS
        precomputed_sv, sv_memo_hit = named_sv_summary(
            state, (named_key, bool(spanning), int(min_sv_len), repr(sv_conflict_options), sv_scope, strand, lift_hap,
                    tuple(sorted(map(str, focus_clusters or ())))), sv_summary_reads,
            None if defer else (lambda: sv_summary_for_reads(sv_summary_reads, start, end, min_sv_len, scope=sv_scope,
                                                             chrom=chrom, conflict_options=sv_conflict_options)))
        if sv_memo_hit:
            server_timings["named_sv_memo_hit"] = 1.0
        sv_deferred = defer and not sv_memo_hit
        sv_summary_reads = None
    from services.read_binary import binary_read_context
    if display_reads and not binary_read_context.get():
        from services.read_columns import has_columns, plain
        display_reads = [plain(r) if has_columns(r) else r for r in display_reads]
    if sampling and not lifted_dataset:
        # On native sampled (Low memory) loads, compact response counts reflect the loaded
        # post-filter reads (matching build_sampled_display_working_set and direct loads),
        # while working_sampling carries pre-filter alignment totals (Round 26 M1).
        resp_total_overlapping = int(sampling.get("loaded", working_set.total_overlapping))
        resp_total_spanning = int(sampling.get("loaded_spanning", working_set.total_spanning))
    else:
        resp_total_overlapping = working_set.total_overlapping
        resp_total_spanning = working_set.total_spanning
    payload = _attach_sv(compact_reads_response_payload(
        multi_library=len(dataset.logical_paths() if hasattr(dataset, "logical_paths") else (getattr(dataset, "paths", None) or ())) > 1,
        display_reads=display_reads,
        width=region_width,
        dataset_id=dataset_id,
        dataset_label=dataset.label,
        dataset_color=dataset.color,
        working_count=working_count,
        total_in_scope=resp_total_spanning if spanning else resp_total_overlapping,
        total_spanning=resp_total_spanning,
        total_overlapping=resp_total_overlapping,
        has_methylation=has_methylation,
        available_layers=available_layers_for_response(dataset, available_annotation_layers),
        sample_seed=sample_seed,
        warning=bam_warning,
        server_elapsed_ms=elapsed * 1000,
        server_timings=server_timings,
        metaprofile=metaprofile,
        metaprofile_read_count=metaprofile_read_count,
        profile_max_reads=profile_max_reads if include_metaprofile else None,
    ), summary_reads=sv_summary_reads, chrom=chrom, start=start, end=end, min_sv_len=min_sv_len,
        include_summary=include_sv_summary and not sv_wraps,
        scope="loaded" if sampling else _sv_summary_scope(state, working_count),
        precomputed=precomputed_sv, conflict_options=sv_conflict_options)
    if sv_deferred:
        payload["sv_summary_deferred"] = True
    if sampling and isinstance(payload, dict):
        # The panel says "N of M reads (sampled)" and offers to load them all.
        payload["working_sampling"] = sampling
    from services.read_binary import binary_read_context
    if binary_read_context.get() and isinstance(payload, dict):
        payload["_region_reuse_safe"] = (
            not active_quality_filters(state) and not active_consensus
            and not circular_chrom_size(state, chrom)
            # The client re-projects from intervals only: live-lift geometry would be left unshifted.
            and not lifted_dataset
        )
    return payload


def _store_direct_reads_cache(cache, key, value, max_reads=100_000, *, state=None, lock=None, check_valid=None, lifted: bool = False):
    """Bound retained region objects, not the number of reads returned.

    A single oversized region remains cacheable. Evict oldest regions before
    inserting, keeping at most ten entries and normally 100k read objects.
    Packing / sizing runs outside ``lock`` so other datasets never stall on it.
    """
    from contextlib import nullcontext
    from services.byte_cache import ByteCache
    if isinstance(cache, ByteCache):
        from services.packed_reads import pack_reads
        from services.working_sets import (
            _prepare_deferred_store,
            _should_defer_pack,
            compact_stale_cache_entries,
        )
        defer = (
            state is not None
            and _should_defer_pack(state, cache, value[0], lifted=lifted)
            and _prepare_deferred_store(state, cache, key, value, display_index=True)
        )
        entry = value if defer else (pack_reads(value[0]), value[1])
        with (lock if lock is not None else nullcontext()):
            if check_valid is None or check_valid():
                cache[key] = entry
        if defer:
            compact_stale_cache_entries(state, cache, display_index=True, keep_key=key)
        return
    with (lock if lock is not None else nullcontext()):
        if check_valid is not None and not check_valid():
            return
        cache.pop(key, None)
        retained = sum(len(entry[0]) for entry in cache.values())
        incoming = len(value[0])
        if incoming == 0:
            return
        while cache and (len(cache) >= 10 or retained + incoming > max_reads):
            oldest = next(iter(cache))
            retained -= len(cache.pop(oldest)[0])
        cache[key] = value


def compact_reads_payload_for_request(state, *, pin_ids: Optional[str] = None, insertion_ids: Optional[str] = None,
                                      sv_summary_only: bool = False, sv_summary_key: Optional[str] = None,
                                      **kwargs) -> dict:
    """Build the `/api/reads/compact` payload for one dataset.

    When the "Min footprints" filter leaves no read in view, the payload says
    how many reads it hid (``hidden_by_min_footprints``), so the read track
    can say a filter is responsible (short reads and amplicons rarely carry 5
    footprints) instead of looking empty. Counted only in that case: one more
    load of the view with every other filter as asked (uncalled reads stay
    hidden: the two filters are independent).

    Min footprints never shows reads without footprint calls (any threshold, 0
    included); ``hide_uncalled=false`` is its "All reads, including uncalled" choice,
    which a negative ``min_footprints`` also asks for. ``signal_counts`` says how many
    reads it hid by reason (``uncalled_hidden``, ``min_footprints_hidden``).
    """
    hidden = kwargs.pop("sv_hidden_reads", None)
    if hidden:
        with sv_summary_hidden(hidden):
            return compact_reads_payload_for_request(state, pin_ids=pin_ids, insertion_ids=insertion_ids,
                                                     sv_summary_only=sv_summary_only, sv_summary_key=sv_summary_key,
                                                     **kwargs)
    kwargs = normalize_min_footprints_choice(kwargs)
    summary_only = query_bool(sv_summary_only, False)
    if summary_only:
        kwargs = {**kwargs, "defer_sv_summary": False, "include_sv_summary": True, "max_reads": 1}
    from services.read_pins import parse_pin_ids, pinned_reads
    from services.lift.reads import lift_display_hap
    from services.server_activity import maybe_test_delay, track_activity
    from services.background_work import is_speculative_read
    req_ds = unwrap_query_default(kwargs.get("dataset_id"), None)
    req_panel = unwrap_query_default(kwargs.pop("panel_key", None), None)
    act_kind = "sv_summary" if summary_only else "reads_compact"
    act_label = "Analysing structural variants…" if summary_only else "Loading reads…"
    act_phase = "computing SV summary" if summary_only else "decoding reads"
    with track_activity(act_kind, act_label, state=state, dataset=req_ds, panel=req_panel, phase=act_phase, background=is_speculative_read()) as _act:
        if not summary_only:
            maybe_test_delay("reads_compact", _act, steps=4, total=1000, unit="reads",
                             phases=("reading BAM", "decoding reads", "decoding reads", "finalizing reads"))
        return _compact_reads_payload_for_request_tracked(
            state, pin_ids=pin_ids, insertion_ids=insertion_ids,
            sv_summary_only=summary_only, sv_summary_key=sv_summary_key, **kwargs,
        )


def _compact_reads_payload_for_request_tracked(state, *, pin_ids: Optional[str] = None, insertion_ids: Optional[str] = None,
                                               sv_summary_only: bool = False, sv_summary_key: Optional[str] = None,
                                               **kwargs) -> dict:
    summary_only = sv_summary_only
    from services.read_pins import parse_pin_ids, pinned_reads
    from services.lift.reads import lift_display_hap
    sv_key = {}
    sink = _sv_key_sink.set(sv_key)
    try:
        with pinned_reads(parse_pin_ids(unwrap_query_default(pin_ids, None))), lift_display_hap(
                unwrap_query_default(kwargs.get("lift_hap"), None),
                sample=not query_bool(kwargs.get("full_working_set"), False)):
            payload = _compact_reads_payload(state, **kwargs)
    finally:
        _sv_key_sink.reset(sink)
    if payload.get("sv_summary_deferred") and sv_key.get("key"):
        payload["sv_summary_key"] = sv_key["key"]
    expected_key = unwrap_query_default(sv_summary_key, None)
    if summary_only and expected_key and sv_key.get("key") != expected_key:
        # The reads or policy changed since the load this follows (a read filter set in another window): no
        # summary of other reads; the client reloads the view.
        return {"dataset_id": payload.get("dataset_id"), "sv_summary_stale": True,
                "server_timings": payload.get("server_timings") or {}}
    if insertion_ids:
        from services.lift.reads import enrich_display_insertions
        payload = enrich_display_insertions(state, payload, insertion_ids, kwargs)
    from services.lift.capability import lifted_display_notices
    notices = lifted_display_notices(state, payload.get("dataset_id"),
                                     include_metaprofile=query_bool(kwargs.get("include_metaprofile"), False))
    if notices:
        payload["live_lift_notices"] = notices
    min_footprints = int(query_int(kwargs.get("min_footprints", 0), 0) or 0)
    if min_footprints > 0 and _empty_payload(payload):
        # Only Min footprints changes: layers, qualities and marks stay as asked,
        # so the quality gates and strand filters judge the same reads.
        unfiltered = _compact_reads_payload(state, **{
            **kwargs,
            "min_footprints": 0,
            "max_reads": 1,
            "include_cigar": False,
            "include_metaprofile": False,
        })
        hidden = _hidden_count(unfiltered, spanning=query_bool(kwargs.get("spanning"), False))
        if hidden > 0:
            payload["hidden_by_min_footprints"] = hidden
    from services.signal_counts import attach_signal_counts
    from services.analysis_query import _resolve_hide_uncalled
    signal_t0 = time.perf_counter()
    # signal_counts: the reads Min footprints hid here, by reason.
    attach_signal_counts(payload, state, payload.get("dataset_id") or kwargs.get("dataset_id"),
                         kwargs["chrom"], kwargs["start"], kwargs["end"],
                         hide_uncalled=_resolve_hide_uncalled(kwargs.get("hide_uncalled")),
                         min_footprints=_effective_min_footprints(state, kwargs.get("dataset_id"), min_footprints),
                         include_duplicates=query_bool(kwargs.get("include_duplicates"), False), include_qcfail=query_bool(kwargs.get("include_qcfail"), False),
                         spanning=query_bool(kwargs.get("spanning"), False))
    signal_ms = (time.perf_counter() - signal_t0) * 1000
    payload.setdefault('server_timings', {})['signal_counts_ms'] = round(signal_ms, 1)
    if 'server_elapsed_ms' in payload:
        payload['server_elapsed_ms'] += signal_ms
    if summary_only:
        # The SV summary a deferred load left out (defer_sv_summary): the same reads' (kept rows and summary).
        return {key: payload[key] for key in ("dataset_id", "sv_summary", "server_timings") if key in payload}
    return payload


def normalize_min_footprints_choice(kwargs: dict) -> dict:
    """Min footprints' "All reads, including uncalled" choice as a negative
    ``min_footprints`` (the frontend's value): no threshold, uncalled reads shown."""
    raw = int(query_int(kwargs.get("min_footprints", 0), 0) or 0)
    if raw >= 0:
        return kwargs
    out = {**kwargs, "min_footprints": 0}
    from services.signal_evidence import parse_hide_uncalled
    if parse_hide_uncalled(getattr(kwargs.get("hide_uncalled"), "default", kwargs.get("hide_uncalled"))) is None:
        out["hide_uncalled"] = False
    return out


def _effective_min_footprints(state, dataset_id, min_footprints) -> int:
    """The threshold the loaders applied (none on a dataset without footprint calls)."""
    from services.query_params import resolve_dataset_id
    dataset = state.get_dataset(resolve_dataset_id(state, dataset_id)) if dataset_id else None
    if dataset is not None and not getattr(dataset, "available_layers", {}).get("footprint", True):
        return 0
    return max(0, int(min_footprints or 0))


def _empty_payload(payload) -> bool:
    """No read in the request's scope passed its filters. Judged on the reads in
    scope, not total_overlapping: a sampled view (Low memory, deep views) reports
    the whole view's alignments there, before the read filters."""
    return isinstance(payload, dict) and _payload_count(
        payload, ("total_in_scope", "total", "total_overlapping", "working_count")) == 0


def _hidden_count(unfiltered, *, spanning: bool = False) -> int:
    """Reads Min footprints hid: none when nothing is in scope without it either
    (e.g. no read spans the view), else the view's reads as the payload counts them
    (the spanning ones when only those are shown)."""
    if _empty_payload(unfiltered):
        return 0
    if spanning:
        return _payload_count(unfiltered, ("total_spanning", "total_in_scope", "total"))
    return _payload_overlapping(unfiltered)


def _payload_overlapping(payload) -> int:
    return _payload_count(payload, ("total_overlapping", "total_in_scope", "total", "working_count"))


def _payload_count(payload, keys) -> int:
    if not isinstance(payload, dict):
        return 0
    for key in keys:
        value = payload.get(key)
        if isinstance(value, (int, float)):
            return int(value)
    return len(payload.get("reads") or [])


def hidden_by_min_footprints_for_dataset(result, *, query, min_footprints: int, rebuild) -> None:
    """compact_all: add ``hidden_by_min_footprints`` to one dataset's result
    (see compact_reads_payload_for_request). ``rebuild(query, min_footprints)``
    builds the result again."""
    if not result or int(min_footprints or 0) <= 0:
        return
    _dataset_id, data = result
    if not _empty_payload(data):
        return
    from dataclasses import replace
    unfiltered = rebuild(replace(query, min_footprints=0), 0)
    hidden = _hidden_count(unfiltered[1], spanning=bool(getattr(query, "spanning", False))) if unfiltered else 0
    if hidden > 0:
        data["hidden_by_min_footprints"] = hidden


def select_compact_all_display_reads(reads, *, start: int, end: int, spanning: bool, max_reads: int,
                                     downsample: Optional[int], coverage_sample: bool, sample_seed: str,
                                     dataset_id: str, chrom: str) -> list:
    """The reads ``/api/reads/compact_all`` draws for one dataset, in display order.

    The first-paint path (services/first_paint.py) runs this same function on
    the reads it decoded first, so both paths pick the same reads."""
    display_reads = sort_compact_reads_for_display(reads)
    target_count = downsample if (downsample is not None and downsample > 0) else max_reads

    if target_count and target_count > 0 and len(display_reads) > target_count:
        if coverage_sample and not spanning:
            display_reads = sample_by_coverage(display_reads, target_count, start, end)
        else:
            # The stable sampling rule (services/stable_sample, 3.1.0): the reads with the smallest blake2b keys of
            # (seed, dataset, read name), the same read in or out whatever the window or its neighbours.
            from services.stable_sample import lowest_k, seed_int, stable_key
            s_int = seed_int(sample_seed)
            display_reads = lowest_k(display_reads, target_count, key=lambda r: stable_key(s_int, dataset_id, str(compact_read_id(r))),
                                     ident=lambda r: str(compact_read_id(r)))
        # Reads the request pins (a read gone to by name) stay in the sample.
        display_reads = sort_compact_reads_for_display(with_pinned(display_reads, reads, compact_read_id))
    return display_reads


def compact_all_dataset_result(
    *,
    state,
    query,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    region_width: int,
    spanning: bool,
    max_reads: int,
    downsample: Optional[int],
    include_methylation: bool,
    include_layers: bool,
    requested_layers,
    include_layer_qualities: bool,
    ml_threshold: int,
    fill_gap_size: Optional[int],
    min_fp_quality: int,
    min_footprints: int,
    include_metaprofile: bool,
    profile_max_reads: int,
    coverage_sample: bool,
    hide_terminal_gaps: bool,
    terminal_gap_threshold: int,
    infer_legacy_layers: bool,
    legacy_nuc_min_size: int,
    sample_seed: str,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    min_sv_len: int = SV_MIN_LEN_DEFAULT,
    include_sv_summary: bool = True,
    sv_conflict_options=None,
    first_paint=None,
    hide_uncalled: Optional[bool] = None,
    strand: Optional[str] = None,
    full_working_set: bool = False,
):
    """Build one dataset payload for `/api/reads/compact_all`.

    SV events come from the cache's floor: a ``min_sv_len`` below it is
    served at the floor (the browser asks /api/reads/compact for those).

    ``first_paint``: a ``services.first_paint.FirstPaintSet``, the reads decoded
    for a first response instead of the whole view. The payload then draws the
    same reads, says it is partial (``first_paint``) and leaves out what is
    computed over every read (SV summary, metaprofile)."""
    min_sv_len = max(SV_MIN_LEN_DEFAULT, normalize_min_sv_len(unwrap_query_default(min_sv_len, SV_MIN_LEN_DEFAULT)))
    from services.background_work import is_speculative_read
    from services.server_activity import maybe_test_delay, track_phase_or_activity
    with track_phase_or_activity(
        "reads_compact", "Loading reads…", state=state, dataset=dataset_id,
        phase="first paint" if first_paint is not None else "decoding reads",
        background=is_speculative_read(),
    ) as _act:
        maybe_test_delay("reads_compact", _act, steps=4, total=1000, unit="reads",
                         phases=("reading BAM", "decoding reads", "filtering reads", "finalizing reads"))
        return _compact_all_dataset_result_tracked(
            state=state, query=query, dataset_id=dataset_id, chrom=chrom, start=start, end=end,
            region_width=region_width, spanning=spanning, max_reads=max_reads, downsample=downsample,
            include_methylation=include_methylation, include_layers=include_layers,
            requested_layers=requested_layers, include_layer_qualities=include_layer_qualities,
            ml_threshold=ml_threshold, fill_gap_size=fill_gap_size, min_fp_quality=min_fp_quality,
            min_footprints=min_footprints, include_metaprofile=include_metaprofile,
            profile_max_reads=profile_max_reads, coverage_sample=coverage_sample,
            hide_terminal_gaps=hide_terminal_gaps, terminal_gap_threshold=terminal_gap_threshold,
            infer_legacy_layers=infer_legacy_layers, legacy_nuc_min_size=legacy_nuc_min_size,
            sample_seed=sample_seed, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
            min_sv_len=min_sv_len, include_sv_summary=include_sv_summary,
            sv_conflict_options=sv_conflict_options, first_paint=first_paint,
            hide_uncalled=hide_uncalled, strand=strand, full_working_set=full_working_set,
        )


def _compact_all_dataset_result_tracked(
    *,
    state,
    query,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    region_width: int,
    spanning: bool,
    max_reads: int,
    downsample: Optional[int],
    include_methylation: bool,
    include_layers: bool,
    requested_layers,
    include_layer_qualities: bool,
    ml_threshold: int,
    fill_gap_size: Optional[int],
    min_fp_quality: int,
    min_footprints: int,
    include_metaprofile: bool,
    profile_max_reads: int,
    coverage_sample: bool,
    hide_terminal_gaps: bool,
    terminal_gap_threshold: int,
    infer_legacy_layers: bool,
    legacy_nuc_min_size: int,
    sample_seed: str,
    include_duplicates: bool = False,
    include_qcfail: bool = False,
    min_sv_len: int = SV_MIN_LEN_DEFAULT,
    include_sv_summary: bool = True,
    sv_conflict_options=None,
    first_paint=None,
    hide_uncalled: Optional[bool] = None,
    strand: Optional[str] = None,
    full_working_set: bool = False,
    _generation_retry: bool = False,
):
    t0 = time.time()
    server_timings: dict[str, float] = {}
    def phase_ms(started_at: float) -> float:
        return (time.perf_counter() - started_at) * 1000

    from services.working_sets import dataset_generation
    orig_hide_uncalled = hide_uncalled
    orig_include_metaprofile = include_metaprofile
    orig_include_sv_summary = include_sv_summary
    ds_generation = dataset_generation(state, dataset_id)
    dataset = state.get_dataset(dataset_id)
    if not dataset:
        return None
    if first_paint is not None and getattr(first_paint, "generation", None) not in (None, ds_generation):
        first_paint = None
    from services.lift.capability import lifted_display_notices
    # Live lift (§3.10, enforced here, not only by the router): no metaprofile and no SV summary.
    lift_notices = lifted_display_notices(state, dataset_id, include_metaprofile=bool(include_metaprofile))
    from services.lift.capability import is_lifted as _lifted_entry
    if _lifted_entry(dataset):
        include_metaprofile = False
        include_sv_summary = False

    effective_requested_layers = requested_layers
    effective_include_layers = include_layers
    effective_include_layer_qualities = include_layer_qualities
    if include_layers and active_quality_filters(state):
        # The quality filters apply to the layers loaded: without their quality values a wildcard filter would pass
        # every call while analyses drop them (3.1.5).
        effective_include_layer_qualities = True
    # Consensus overlays project onto the source TF/nuc/MSP layers; load them
    # on every path (the working-set path also does this in build_working_set).
    from services.consensus_workflow import active as consensus_active
    if consensus_active(state, dataset_id, chrom, start, end):
        effective_requested_layers = consensus_overlay_source_layers(
            state, dataset, dataset_id, chrom, start, end, requested_layers,
        )
        effective_include_layers = True

    warning = bam_index_warning(dataset)
    from services.working_sets import effective_hide_uncalled
    if hide_uncalled is None:
        hide_uncalled = getattr(query, "hide_uncalled", None)
    from services.analysis_query import _resolve_hide_uncalled
    request_hides_uncalled = _resolve_hide_uncalled(hide_uncalled)  # the counts' setting
    hide_uncalled = effective_hide_uncalled(dataset, hide_uncalled)
    direct = needs_direct_read_load(
        dataset,
        min_fp_quality=min_fp_quality,
        hide_terminal_gaps=hide_terminal_gaps,
        terminal_gap_threshold=terminal_gap_threshold,
        include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        ml_threshold=ml_threshold,
        include_methylation=include_methylation,
    )

    lift_ds = state.datasets.get(dataset_id)
    from services.lift.capability import is_lifted as _is_lifted
    fast_broad = None
    working_set = None
    reads = None
    direct_sampling = None
    was_broad_cache_hit = False

    if direct:
        phase_t0 = time.perf_counter()
        # When hide_terminal_gaps is active, load spanning_only=False and apply visible
        # projected-geometry spanning (_named_row_spans) after decoding so batched direct
        # loads agree with single-dataset /api/reads/compact and working sets (Round 32 M3).
        direct_layer_key = make_layer_key(effective_include_layers, effective_requested_layers)
        raw_direct_reads = load_direct_reads_for_dataset(
            state,
            dataset,
            chrom=chrom,
            start=start,
            end=end,
            spanning_only=(spanning and not hide_terminal_gaps),
            include_methylation=include_methylation,
            ml_threshold=ml_threshold,
            min_fp_quality=min_fp_quality,
            include_cigar=False,
            hide_terminal_gaps=hide_terminal_gaps,
            terminal_gap_threshold=terminal_gap_threshold,
            include_layers=effective_include_layers,
            requested_layers=effective_requested_layers,
            include_layer_qualities=effective_include_layer_qualities,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            include_duplicates=include_duplicates, include_qcfail=include_qcfail,
            min_footprints=(
                min_footprints
                if getattr(dataset, "available_layers", {}).get("footprint", True)
                else 0
            ),
            hide_uncalled=hide_uncalled,
        )
        server_timings["direct_load_ms"] = phase_ms(phase_t0)
        # Working sets apply the active quality gates (after the scan overlay); so must this path.
        reads = apply_quality_filters_to_reads(
            scan_overlay_before_filters(state, dataset_id, chrom, start, end, raw_direct_reads),
            active_quality_filters(state),
        )
        def _direct_batch_spans(read: dict) -> bool:
            if _has_alignment_bounds(read):
                return int(read["reference_start"]) <= start and int(read["reference_end"]) >= end
            return is_read_spanning(read, region_width)
        direct_total_overlapping = len(reads)
        direct_total_spanning = sum(1 for r in reads if _direct_batch_spans(r))
        if spanning and hide_terminal_gaps:
            reads = [r for r in reads if _direct_batch_spans(r)]
            direct_total_spanning = len(reads)
        direct_sampling = sampling_info(
            raw_direct_reads,
            start,
            end,
            direct_total_overlapping,
            direct_total_spanning,
        )
    else:
        q_filters = list(active_quality_filters(state))
        sv_wraps_view = bool(circular_chrom_size(state, chrom)) and circular_region_wraps(
            start, end, circular_chrom_size(state, chrom),
        )
        is_standard_query = (
            isinstance(query, AnalysisReadQuery)
            and "build_working_set" not in query.__dict__
            and hasattr(state, "_broad_cache")
            and "build_working_set" not in state.__dict__
            and query.read_ids_for_dataset(dataset_id) is None
            and not query.exclude_read_ids_by_dataset.get(dataset_id)
        )
        can_try_broad = (
            first_paint is None
            and is_standard_query
            and not _lifted_entry(dataset)
            and not sv_wraps_view
            and getattr(dataset, "data_type", None) in ("bam", "bigbed")
        )
        target_display_cap = downsample if (downsample is not None and downsample > 0) else max_reads
        # Deep BAM display sampling (same bounded ~4k-read path as /api/reads/compact):
        # avoids decoding 100k+ reads when only drawing a capped display sample in Fit mode.
        # If an unsampled broad-cache entry already covers this locus, reuse it immediately.
        can_use_sampled_display = (
            can_try_broad
            and getattr(dataset, "data_type", None) == "bam"
            and not isinstance(getattr(dataset, "read_pool", None), dict)
            and bool(target_display_cap and target_display_cap > 0)
            and not int(getattr(state, "max_working_reads", 0) or 0)
            and not full_working_set
            and not (fill_gap_size and fill_gap_size > 0)
            and not consensus_active(state, dataset_id, chrom, start, end)
            and not state.__dict__.get("scan_registry")
            and not quality_filters_require_full_projection(q_filters)
        )
        from services.working_sets import (
            cap_working_reads_preserving_pins,
            display_layers_only,
            has_warm_unsampled_cache_entry,
        )
        full_broad_hit = False
        if can_try_broad:
            probe_layer_key = make_layer_key(effective_include_layers, effective_requested_layers)
            full_broad_hit = has_warm_unsampled_cache_entry(
                state,
                dataset,
                dataset_id,
                chrom,
                start,
                end,
                spanning=spanning,
                min_footprints=min_footprints,
                hide_uncalled=hide_uncalled,
                include_methylation=include_methylation,
                layer_key=probe_layer_key,
                include_layer_qualities=bool(effective_include_layer_qualities),
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                quality_filters=q_filters,
                sample_seed=sample_seed,
                terminal_bp=short_terminal_footprint_bp_for(state),
                now=time.time(),
                expand_wildcard=not display_layers_only.get(),
            )
        if can_use_sampled_display and not full_broad_hit:
            from services.read_sampling import sample_level as _display_sample_level
            if _display_sample_level(state, dataset, chrom, start, end) > 0:
                phase_t0 = time.perf_counter()
                working_set, _sampled_wc = build_sampled_display_working_set(
                    state,
                    dataset_id,
                    chrom,
                    start,
                    end,
                    max_reads=0,
                    spanning=spanning,
                    min_footprints=min_footprints,
                    hide_uncalled=hide_uncalled,
                    include_methylation=include_methylation,
                    include_layers=effective_include_layers,
                    requested_layers=effective_requested_layers,
                    include_layer_qualities=effective_include_layer_qualities,
                    build_bam_reads=display_bam_loader(state, build_direct_bam_reads),
                    build_bigbed_reads=lambda *args, **kwargs: build_direct_bigbed_reads(
                        *args, **{"short_terminal_footprint_bp": short_terminal_footprint_bp_for(state), **kwargs},
                    ),
                    load_bigbed_marks=load_direct_bigbed_marks,
                    infer_legacy_layers=infer_legacy_layers,
                    legacy_nuc_min_size=legacy_nuc_min_size,
                    quality_filters=q_filters,
                    timings=server_timings,
                    full_working_set=False,
                    min_broad_multiplier=3,
                )
                # Respect configured max_working_reads cap (e.g. Low memory) while preserving pinned reads.
                cap = int(getattr(state, "max_working_reads", 0) or 0)
                if cap > 0 and len(working_set.reads) > cap:
                    working_set.reads = cap_working_reads_preserving_pins(
                        working_set.reads, cap, seed=f"{sample_seed}:working_set:{dataset_id}:{chrom}",
                    )
                server_timings["working_set_ms"] = phase_ms(phase_t0)

        can_use_display_index = (
            working_set is None
            and can_try_broad
            and bool(target_display_cap and target_display_cap > 0)
            and not strand
            and not (fill_gap_size and fill_gap_size > 0)
            and not include_methylation
            and not include_metaprofile
            and not consensus_active(state, dataset_id, chrom, start, end)
            and not state.__dict__.get("scan_registry")
            and not int(getattr(state, "max_working_reads", 0) or 0)
            and getattr(state, "performance", {}).get("effective") != "low"
            and not quality_filters_require_full_projection(q_filters)
        )
        if can_use_display_index:
            from services.working_sets import try_compact_all_display_from_broad
            phase_t0 = time.perf_counter()
            fast_broad, was_broad_cache_hit = try_compact_all_display_from_broad(
                state,
                dataset_id,
                chrom,
                start,
                end,
                spanning=spanning,
                max_reads=max_reads,
                downsample=downsample,
                coverage_sample=coverage_sample,
                sample_seed=sample_seed,
                min_footprints=min_footprints,
                hide_uncalled=hide_uncalled,
                include_methylation=include_methylation,
                include_layers=effective_include_layers,
                requested_layers=effective_requested_layers,
                include_layer_qualities=effective_include_layer_qualities,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                build_bam_reads=display_bam_loader(state, build_direct_bam_reads),
                build_bigbed_reads=lambda *args, **kwargs: build_direct_bigbed_reads(
                    *args, **{"short_terminal_footprint_bp": short_terminal_footprint_bp_for(state), **kwargs},
                ),
                load_bigbed_marks=load_direct_bigbed_marks,
                quality_filters=q_filters,
                can_use_display_index=True,
                timings=server_timings,
            )
            if was_broad_cache_hit:
                server_timings["broad_cache_hit"] = 1.0
            if fast_broad is not None and "fallback_working_set" in fast_broad:
                working_set = fast_broad["fallback_working_set"]
                fast_broad = None
                server_timings["working_set_ms"] = phase_ms(phase_t0)
            elif fast_broad is not None:
                server_timings["working_set_ms"] = phase_ms(phase_t0)

        if fast_broad is None and working_set is None:
            phase_t0 = time.perf_counter()
            build_extra = {}
            if first_paint is None and is_standard_query:
                build_extra["quality_filters"] = q_filters
                if full_broad_hit:
                    # Warm unsampled broad cache hit: skip compact_all_broad_multiplier (which probes BAM handles).
                    build_extra["broad_prefetch_multiplier"] = 1
                elif not include_methylation:
                    from services.working_sets import compact_all_broad_multiplier
                    eff_mf = min_footprints if getattr(dataset, "available_layers", {}).get("footprint", True) else 0
                    build_extra["broad_prefetch_multiplier"] = compact_all_broad_multiplier(
                        state, dataset, chrom, start, end, eff_mf,
                    )
            if first_paint is not None:
                working_set = first_paint.working_set
            else:
                from services.working_sets import working_set_cache_hit_sink
                hit_sink: list[bool] = []
                sink_token = working_set_cache_hit_sink.set(hit_sink)
                try:
                    working_set = query.build_working_set(
                        state,
                        dataset_id,
                        include_layers=effective_include_layers,
                        requested_layers=effective_requested_layers,
                        include_layer_qualities=effective_include_layer_qualities,
                        **build_extra,
                    )
                finally:
                    working_set_cache_hit_sink.reset(sink_token)
                if any(hit_sink):
                    server_timings["broad_cache_hit"] = 1.0
            server_timings["working_set_ms"] = phase_ms(phase_t0)
            if first_paint is not None:
                server_timings.update(first_paint.timings)
                # Every read in view is not loaded yet: what is computed over all of them waits for the full set.
                include_metaprofile = False
                include_sv_summary = False
        if fast_broad is None:
            reads = list(working_set.reads)

    if fast_broad is not None:
        total_spanning = fast_broad["total_spanning"]
        total_overlapping = fast_broad["total_overlapping"]
        total_count = fast_broad["working_count"]
        has_methylation = False
        profile_reads = []
        server_timings["profile_pool_ms"] = 0.0
        display_reads = fast_broad["display_reads"]
        summary_source_reads = fast_broad["summary_reads"]
        metaprofile = None
    else:
        if _is_lifted(lift_ds):
            # A lifted dataset in the combined request: the display's supplementary/alternative settings.
            from services.lift.reads import filter_lift_display
            reads = apply_min_footprint_filter(filter_lift_display(reads, lift_ds), lift_ds, min_footprints)
        # A DAF panel's strand, as /api/reads/compact applies it (3.1.4 merge Codex #8: the working-set export).
        stranded_from = None
        if strand:
            from services.read_strand import filter_reads_by_strand, strand_calls
            stranded_from = reads
            reads = filter_reads_by_strand(reads, strand, strand_calls(state, dataset_id))
        if fill_gap_size and fill_gap_size > 0:
            phase_t0 = time.perf_counter()
            reads = [fill_small_gaps_in_read(read, fill_gap_size) for read in reads]
            server_timings["fill_gaps_ms"] = phase_ms(phase_t0)

        if direct:
            total_spanning = direct_total_spanning
            total_overlapping = direct_total_overlapping
        elif first_paint is not None:
            total_spanning = first_paint.total_spanning
            total_overlapping = first_paint.total_overlapping
        else:
            total_spanning = working_set.total_spanning
            total_overlapping = working_set.total_overlapping
        if stranded_from is not None and not direct:
            from services.read_strand import strand_totals
            total_overlapping, total_spanning = strand_totals(stranded_from, reads, total_overlapping, region_width)

        if direct:
            cap = int(getattr(state, "max_working_reads", 0) or 0)
            if cap > 0 and len(reads) > cap:
                from services.working_sets import cap_working_reads_preserving_pins
                reads = cap_working_reads_preserving_pins(reads, cap, seed=f"{sample_seed}:working_set:{dataset_id}:{chrom}")
        total_count = len(reads) if first_paint is None else first_paint.total_overlapping
        has_methylation = compact_reads_have_methylation(reads)

        phase_t0 = time.perf_counter()
        if include_metaprofile:
            profile_reads = sort_compact_reads_for_display(reads)
            if profile_max_reads > 0 and len(profile_reads) > profile_max_reads:
                profile_seed = f"{sample_seed}:compact_all_profile:{dataset_id}:{chrom}:{start}:{end}"
                profile_reads = sort_compact_reads_for_display(
                    sample_stable_by_id(profile_reads, profile_max_reads, profile_seed)
                )
        else:
            profile_reads = []
        server_timings["profile_pool_ms"] = phase_ms(phase_t0)

        phase_t0 = time.perf_counter()
        display_reads = select_compact_all_display_reads(
            reads, start=start, end=end, spanning=spanning, max_reads=max_reads, downsample=downsample,
            coverage_sample=coverage_sample, sample_seed=sample_seed, dataset_id=dataset_id, chrom=chrom)
        display_reads = apply_consensus_display_overlays(
            state,
            dataset_id,
            chrom,
            start,
            end,
            display_reads,
            total_overlapping=total_overlapping,
            total_spanning=total_spanning,
            # The normal working-set path already projected the full cohort. Only
            # sampling/sorting borrowed rows is safe to reuse; gap rewriting and
            # direct loads retain the existing final-projection path.
            projection_source=working_set if not direct and not (fill_gap_size and fill_gap_size > 0) else None,
        )
        server_timings["display_sample_ms"] = phase_ms(phase_t0)

        metaprofile = None
        if include_metaprofile and profile_reads:
            phase_t0 = time.perf_counter()
            nucs = compute_metaprofile_from_compact_reads(profile_reads, region_width, 90, 100000)
            smalls = compute_metaprofile_from_compact_reads(profile_reads, region_width, 10, 90)
            if len(nucs) > 500:
                step = len(nucs) // 500
                nucs, smalls = nucs[::step], smalls[::step]
            metaprofile = {
                "nucleosome_profile": nucs.tolist(),
                "subnuc_profile": smalls.tolist(),
            }
            server_timings["metaprofile_ms"] = phase_ms(phase_t0)
        summary_source_reads = reads

    # If the dataset was replaced mid-load, retry once so effective filters, capabilities,
    # and response metadata (label, color, available_layers) match the new dataset.
    if not _generation_retry and (
        dataset_generation(state, dataset_id) != ds_generation
        or state.get_dataset(dataset_id) is not dataset
    ):
        return _compact_all_dataset_result_tracked(
            state=state,
            dataset_id=dataset_id,
            query=query,
            chrom=chrom,
            start=start,
            end=end,
            region_width=region_width,
            spanning=spanning,
            max_reads=max_reads,
            downsample=downsample,
            coverage_sample=coverage_sample,
            include_methylation=include_methylation,
            ml_threshold=ml_threshold,
            min_fp_quality=min_fp_quality,
            hide_terminal_gaps=hide_terminal_gaps,
            terminal_gap_threshold=terminal_gap_threshold,
            include_layers=include_layers,
            requested_layers=requested_layers,
            include_layer_qualities=include_layer_qualities,
            include_metaprofile=orig_include_metaprofile,
            profile_max_reads=profile_max_reads,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            include_duplicates=include_duplicates,
            include_qcfail=include_qcfail,
            min_footprints=min_footprints,
            fill_gap_size=fill_gap_size,
            sample_seed=sample_seed,
            min_sv_len=min_sv_len,
            include_sv_summary=orig_include_sv_summary,
            sv_conflict_options=sv_conflict_options,
            first_paint=None,
            hide_uncalled=orig_hide_uncalled,
            strand=strand,
            full_working_set=full_working_set,
            _generation_retry=True,
        )

    from services.read_binary import binary_read_context
    if display_reads and not binary_read_context.get():
        from services.read_columns import has_columns, plain
        display_reads = [plain(r) if has_columns(r) else r for r in display_reads]
    result = {
        **compact_read_count_fields(
            display_count=len(display_reads),
            working_count=total_count,
            total_in_scope=total_count,
            total_spanning=total_spanning,
            total_overlapping=total_overlapping,
        ),
        "reads": display_reads,
        "label": dataset.label,
        "color": dataset.color,
        "has_methylation": has_methylation,
        "available_layers": available_layers_for_response(
            dataset,
            compact_reads_available_layers(display_reads),
        ),
        "metaprofile": metaprofile,
        **({"live_lift_notices": lift_notices} if lift_notices else {}),
        "metaprofile_read_count": len(profile_reads) if include_metaprofile else 0,
        "profile_max_reads": profile_max_reads,
        "sample_seed": sample_seed,
        "server_timings": {name: round(elapsed, 1) for name, elapsed in server_timings.items()},
    }
    if warning:
        result["warning"] = warning
    if first_paint is not None:
        result["first_paint"] = first_paint.info(len(display_reads))
    sampled_meta = (getattr(working_set, "sampling", None) if working_set is not None else None) or direct_sampling
    if sampled_meta:
        result["working_sampling"] = sampled_meta
    sv_wraps = bool(circular_chrom_size(state, chrom)) and circular_region_wraps(
        start, end, circular_chrom_size(state, chrom))
    phase_t0 = time.perf_counter()
    include_summary = query_bool(include_sv_summary, True) and not sv_wraps
    summary_scope = "loaded" if sampled_meta else _sv_summary_scope(state, total_count)
    # A cached working set's (or packed broad cohort's) reads never change: its SV
    # summary for the same view and settings is kept on it (unless lift display rows replaced them).
    memo = memo_lock = memo_key = precomputed = None
    if include_summary and not direct and not _is_lifted(lift_ds) and summary_source_reads is not None:
        import json as _json
        from collections import OrderedDict as _OrderedDict
        if fast_broad is not None:
            broad_host = fast_broad["broad_reads"]
            memo_lock = getattr(broad_host, "_lock", None)
            memo_key = (
                chrom, start, end, min_sv_len, summary_scope, bool(spanning), fast_broad["layer_key"],
                len(summary_source_reads),
                _json.dumps(sv_conflict_options, sort_keys=True, default=str), _sv_summary_hidden_key(),
            )
            if memo_lock is not None:
                with memo_lock:
                    memo = broad_host.__dict__.setdefault("_sv_summary_memo", _OrderedDict())
                    precomputed = memo.get(memo_key)
                    if precomputed is not None and isinstance(memo, _OrderedDict):
                        memo.move_to_end(memo_key)
            else:
                memo = broad_host.__dict__.setdefault("_sv_summary_memo", _OrderedDict())
                precomputed = memo.get(memo_key)
        elif working_set is not None and not strand:
            # Never memoize dynamically strand-filtered subsets on a shared working set
            # (CT and GA views can have equal length while containing different reads).
            memo_lock, _ = _broad_cache_sync(state)
            memo_key = (chrom, start, end, min_sv_len, summary_scope, len(summary_source_reads),
                        _json.dumps(sv_conflict_options, sort_keys=True, default=str), _sv_summary_hidden_key())
            with memo_lock:
                memo = working_set.__dict__.setdefault("_sv_summary_memo", _OrderedDict())
                if not isinstance(memo, _OrderedDict):
                    memo = _OrderedDict(memo)
                    working_set._sv_summary_memo = memo
                precomputed = memo.get(memo_key)
                if precomputed is not None:
                    memo.move_to_end(memo_key)
        if precomputed:
            import copy as _copy
            precomputed = _copy.deepcopy(precomputed)  # responses never share mutable summaries
    sv_cohort_host = (
        fast_broad["broad_reads"]
        if (fast_broad is not None
            and summary_source_reads is getattr(getattr(fast_broad["broad_reads"], "_display_index", None), "metadata", None))
        else None
    )
    _attach_sv(result, summary_reads=None if sv_wraps else summary_source_reads, chrom=chrom, start=start, end=end,
               min_sv_len=min_sv_len, include_summary=include_summary,
               scope=summary_scope, conflict_options=sv_conflict_options, precomputed=precomputed,
               cohort_cache_host=sv_cohort_host)
    if memo is not None and precomputed is None:
        import copy as _copy
        stored = _copy.deepcopy(result.get("sv_summary", False))
        if memo_lock is not None:
            with memo_lock:
                memo[memo_key] = stored
                if isinstance(memo, _OrderedDict):
                    memo.move_to_end(memo_key)
                    while len(memo) > 8:
                        memo.popitem(last=False)
        else:
            memo[memo_key] = stored
            if isinstance(memo, _OrderedDict):
                memo.move_to_end(memo_key)
                while len(memo) > 8:
                    memo.popitem(last=False)
    server_timings["sv_summary_ms"] = phase_ms(phase_t0)
    from services.signal_counts import attach_signal_counts
    phase_t0 = time.perf_counter()
    attach_signal_counts(result, state, dataset_id, chrom, start, end, hide_uncalled=request_hides_uncalled,
                         min_footprints=(min_footprints if getattr(dataset, "available_layers", {}).get("footprint", True) else 0),
                         include_duplicates=include_duplicates, include_qcfail=include_qcfail, spanning=spanning)
    server_timings["signal_counts_ms"] = phase_ms(phase_t0)
    result["server_timings"] = {name: round(elapsed, 1) for name, elapsed in server_timings.items()}
    result["server_elapsed_ms"] = round((time.time() - t0) * 1000, 1)
    return dataset_id, result
