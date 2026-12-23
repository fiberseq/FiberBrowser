"""Shared helpers for read API routers."""
from __future__ import annotations

import os
from contextvars import ContextVar
from typing import Optional

from services.bam_handles import get_bam_handle
from services.bigbed_detection import detect_overlay_type
from services.bigbed_handles import get_bigbed_handle
from services.compact_read_loader import (
    _bam_wrap_length_for,
    build_compact_reads_from_bam,
    build_compact_reads_from_bigbed,
    short_terminal_footprint_bp_for,
)
from services.bigbed_read_loader import load_methyl_from_bigbed
from services.diagnostics import env_flag_enabled, log_if_enabled
from services.read_response_payloads import compact_reads_response_payload
from utils.responses import ORJSONResponse

READ_DIAGNOSTICS_ENV = "FIBERBROWSER_READ_DIAGNOSTICS"
READ_LOG_THRESHOLD_ENV = "FIBERBROWSER_READ_LOG_THRESHOLD"
DEFAULT_READ_LOG_THRESHOLD_SECONDS = 1.0


def read_log_threshold_seconds() -> float:
    raw = os.environ.get(READ_LOG_THRESHOLD_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_READ_LOG_THRESHOLD_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_READ_LOG_THRESHOLD_SECONDS


def should_log_read_request(elapsed_seconds: float) -> bool:
    return (
        env_flag_enabled(READ_DIAGNOSTICS_ENV)
        or elapsed_seconds >= read_log_threshold_seconds()
    )


def log_read_diagnostic(message: str) -> None:
    log_if_enabled(READ_DIAGNOSTICS_ENV, message)


def log_read_request(message: str, elapsed_seconds: float) -> None:
    if should_log_read_request(elapsed_seconds):
        print(message)


def _bam_options(state, bam_path, chrom, kwargs):
    kwargs = dict(kwargs)
    kwargs.setdefault("bam_handle_getter", get_bam_handle)
    kwargs.setdefault("chrom_map", getattr(state, "chrom_map", None))
    # Plasmid maps linked to this file's contigs, in this workspace only.
    from services.plasmid_reconcile import contig_links
    kwargs.setdefault("contig_links", contig_links(state, path=bam_path))
    # Origin-spanning records wrap on contigs the browser treats as circular
    # (TP:circular ones wrap whatever the flags say).
    from services.circular_genome import is_circular_chrom
    kwargs.setdefault("circular", bool(is_circular_chrom(state, chrom)))
    # Read-end footprints under the cutoff are dropped for this workspace's
    # display and analyses alike (Edges / terminal gaps settings).
    kwargs.setdefault("short_terminal_footprint_bp", short_terminal_footprint_bp_for(state))
    from services.sv_alleles import reference_identity
    kwargs.setdefault('sv_reference', reference_identity(state)[0])
    from services.read_edge_cache import edge_fetch_regions
    if edge_fetch_regions.get() is not None:
        kwargs['fetch_regions'] = edge_fetch_regions.get()
    if unclipped_spans.get():
        kwargs['keep_source_spans'] = True
    return kwargs


# Set by an analysis that reads every call whole (State rules, audit 63 e8): its reads keep each call's reference span
# unclipped by the region (``source_intervals``, primary and layers). Its own cache entry (working_sets.read_load_token).
unclipped_spans: ContextVar[bool] = ContextVar("unclipped_spans", default=False)
# Set by a view's full set built after its first paint (compact_all ``background=true``): its reads
# are decoded on this many decode worker processes, whatever the view's depth. The view's datasets
# share the configured decode workers (0: off).
full_set_on_workers: ContextVar[int] = ContextVar("full_set_on_workers", default=0)
# Set by an interactive full-cohort read request (``/api/reads/compact?full_working_set=true``,
# e.g. after clustering a deep BAM): allows worker-process decoding once the region's estimated
# read count reaches the deep threshold (>= 20,000), keeping small BAMs in-process.
full_working_set_parallel: ContextVar[bool] = ContextVar("full_working_set_parallel", default=False)
# Set by a first paint (services/first_paint.py): its scoped decode of the drawn reads runs on this many
# decode worker processes per dataset (0: in this process).
first_paint_on_workers: ContextVar[int] = ContextVar("first_paint_on_workers", default=0)


# Named reads (read_sampling.named_decode) from which a load decodes on the decode workers (performance profile's
# decode_workers > 1); fewer decode in the request's thread (spawning the workers costs more than it saves).
NAMED_PARALLEL_MIN_IDS = 3000


def _live_nuc_outputs(bam_path, kwargs) -> bool:
    """Whether this load's rows take nucleosome outputs computed in this process (services/nuc/layers.injector):
    a spawned decode worker has none of them, so such a load decodes here."""
    from services.nuc.store import STORE
    return STORE.has_rows(bam_path)


def _named_decode_active() -> bool:
    from services.read_sampling import named_decode
    return bool(named_decode.get())


def _named_offsets(bam_path, chrom, start, end, kwargs, scoped):
    """The named records' seek points for the decode workers, when an earlier named load here noted the region's
    record offsets (services/record_offsets); None otherwise (the workers scan the region)."""
    if kwargs.get('fetch_regions') is not None or kwargs.get('include_lift_meta') or kwargs.get('include_supplementary'):
        return None
    try:
        from services.record_offsets import lookup
        from utils.chrom import resolve_reference_name
        bam = get_bam_handle(bam_path)
        actual = resolve_reference_name(chrom, bam.references, kwargs.get('chrom_map') or {},
                                        links=kwargs.get('contig_links'))
        region = lookup(bam_path, actual, start, end) if actual is not None else None
        return region.named(scoped.keep) if region is not None else None
    except Exception:
        return None


def _record_cluster_sample_extents(scoped, cluster_sample, bam_path, start: int, end: int, reads,
                                   *, record_kept: bool = True) -> None:
    """Populate sampler kept/skipped alignment extents after a named/parallel cluster-sample decode.

    ``path_totals`` was counted over the clustering sample's own viewport ``[cluster_sample.start, cluster_sample.end)``,
    whereas ``start..end`` here may be a wider broad-prefetch window containing it. Anchor kept counts and synthetic
    skipped extents to the sample's viewport so ``sampling_info`` over that viewport reports exact totals."""
    cs_start = int(getattr(cluster_sample, "start", 0) or 0)
    cs_end = int(getattr(cluster_sample, "end", 0) or 0)
    if cs_end > cs_start and start <= cs_start and end >= cs_end:
        ext_start, ext_end = cs_start, cs_end
    else:
        ext_start, ext_end = start, end
    kept = 0
    kept_span = 0
    for r in reads:
        rs = r.get("reference_start")
        re_ = r.get("reference_end")
        if isinstance(rs, int) and isinstance(re_, int):
            if record_kept:
                scoped.kept(rs, re_)
            if rs < ext_end and re_ > ext_start:
                kept += 1
                if rs <= ext_start and re_ >= ext_end:
                    kept_span += 1
    path_total = path_span = None
    for p, pt, ps in getattr(cluster_sample, "path_totals", ()) or ():
        if p == bam_path:
            path_total, path_span = pt, ps
            break
    if path_total is None:
        path_total = int(getattr(cluster_sample, "total", 0) or 0)
        path_span = 0
    skip_total = max(0, path_total - kept)
    skip_span = min(skip_total, max(0, path_span - kept_span))
    for _ in range(skip_span):
        scoped.skip(ext_start, ext_end)
    non_span_end = min(ext_end, ext_start + 1) if ext_end > ext_start else ext_end
    for _ in range(skip_total - skip_span):
        scoped.skip(ext_start, non_span_end)


def build_direct_bam_reads(state, bam_path, chrom, start, end, **kwargs):
    """Load BAM compact reads without routing through server compatibility wrappers."""
    kwargs = _bam_options(state, bam_path, chrom, kwargs)
    config = getattr(state, 'performance', {})
    workers = config.get('decode_workers', 1)
    from services.background_work import is_interactive_read, is_speculative_read
    from services.read_stream import is_prefetch
    from services.packed_reads import bounded_analysis
    from services.read_sampling import active_sampler, named_decode
    from services.cluster_sample import cluster_sample_scope
    speculative = is_prefetch() or is_speculative_read()
    fp_workers = first_paint_on_workers.get()
    scoped = active_sampler()
    cluster_sample = cluster_sample_scope.get()
    if (fp_workers > 1 and workers > 1 and not speculative and scoped is not None and scoped.only_ids is not None and scoped.exact_ids
            and scoped.max_records is None and os.path.isfile(bam_path) and not kwargs.get('circular')
            and not bounded_analysis.get() and not _bam_requires_wrap(bam_path, chrom, kwargs)):
        # A first paint's drawn reads, split by name across worker processes (the same scoped decode in each).
        from services.parallel_reads import parallel_bam_reads
        options = {key: value for key, value in kwargs.items() if key != 'bam_handle_getter'}
        options['_only_ids'] = sorted(scoped.only_ids)
        if _named_decode_active():
            options['_named_decode'] = True
            offsets = _named_offsets(bam_path, chrom, start, end, kwargs, scoped)
            if offsets is not None:
                options['_named_offsets'] = offsets
        return parallel_bam_reads(bam_path, chrom, start, end, options, min(workers, fp_workers), capacity=workers,
                                  estimated_total=len(scoped.only_ids))
    named_active = _named_decode_active()
    if (scoped is not None and scoped.only_ids is not None and scoped.max_records is None and workers > 1
            and not speculative
            and len(scoped.only_ids) >= NAMED_PARALLEL_MIN_IDS and (named_active or cluster_sample is not None)
            and not _live_nuc_outputs(bam_path, kwargs)
            and os.path.isfile(bam_path) and not kwargs.get('circular') and not bounded_analysis.get()
            and not _bam_requires_wrap(bam_path, chrom, kwargs)):
        # A large named load (a cluster refill's visible clusters or a deep cluster preparation sample):
        # the same named decode, split by name across worker processes.
        from services.parallel_reads import parallel_bam_reads
        options = {key: value for key, value in kwargs.items() if key != 'bam_handle_getter'}
        options.update(_only_ids=sorted(scoped.only_ids), _raw_aliases=sorted(scoped.raw_aliases or ()),
                       _exact_ids=bool(scoped.exact_ids), _named_decode=True)
        offsets = _named_offsets(bam_path, chrom, start, end, kwargs, scoped)
        if offsets is not None:
            options['_named_offsets'] = offsets
        reads = parallel_bam_reads(bam_path, chrom, start, end, options, workers, capacity=workers,
                                   estimated_total=len(scoped.only_ids))
        if cluster_sample is not None and not named_active:
            _record_cluster_sample_extents(scoped, cluster_sample, bam_path, start, end, reads)
        return reads
    # Sampled first views still decompress every fetched BAM record. htslib's
    # bounded native threads accelerate that work without changing the sample.
    # Keep the reader request-local: pooled files must not leave one idle native
    # thread pool per BAM in the shared handle cache.
    if ((is_interactive_read() or cluster_sample is not None) and not is_prefetch()
            and scoped is not None and scoped.level > 0
            and os.path.isfile(bam_path)):
        use_named_cs = (cluster_sample is not None and not named_active
                        and scoped.only_ids is not None and not bounded_analysis.get())
        named_tok = named_decode.set(True) if use_named_cs else None
        try:
            if config.get('bam_threads', 1) > 1 and kwargs.get('bam_handle_getter') is get_bam_handle:
                from services.bam_handles import transient_bam_handle
                with transient_bam_handle(bam_path, threads=config['bam_threads']) as bam:
                    kwargs['bam_handle_getter'] = lambda path: bam if path == bam_path else get_bam_handle(path)
                    reads = build_compact_reads_from_bam(bam_path, chrom, start, end, **kwargs)
            else:
                reads = build_compact_reads_from_bam(bam_path, chrom, start, end, **kwargs)
        finally:
            if named_tok is not None:
                named_decode.reset(named_tok)
        if use_named_cs:
            _record_cluster_sample_extents(scoped, cluster_sample, bam_path, start, end, reads, record_kept=False)
        return reads
    on_workers = full_set_on_workers.get()
    if (workers > 1 and not bounded_analysis.get()
            and (on_workers or full_working_set_parallel.get() or not is_interactive_read())
            and not speculative and not kwargs.get('circular')):
        from services.read_sampling import active_sampler, estimate_reads
        est = estimate_reads(bam_path, chrom, start, end, chrom_map=kwargs.get('chrom_map')) or 0 if os.path.isfile(bam_path) and active_sampler() is None else 0
        if (os.path.isfile(bam_path) and active_sampler() is None
                and (on_workers or est >= 20000)
                and not _bam_requires_wrap(bam_path, chrom, kwargs)):
            from services.parallel_reads import parallel_bam_reads
            options = {key: value for key, value in kwargs.items() if key != 'bam_handle_getter'}
            est_total = est if est > 0 else None
            if on_workers:
                return parallel_bam_reads(bam_path, chrom, start, end, options, min(workers, on_workers),
                                          capacity=workers, estimated_total=est_total)
            return parallel_bam_reads(bam_path, chrom, start, end, options, workers, estimated_total=est_total)
    return build_compact_reads_from_bam(bam_path, chrom, start, end, **kwargs)


def _bam_requires_wrap(path, chrom, options):
    # A BAM's TP:circular declaration can apply even when a public workspace
    # cannot update its shared chromosome flags. Streaming raw worker blocks
    # cannot bypass the head/tail join that these records require.
    return _bam_wrap_length_for(path, chrom, bool(options.get('circular')),
        options.get('bam_handle_getter'), options.get('chrom_map'), options.get('contig_links')) is not None


def display_bam_loader(state, load_one=build_direct_bam_reads):
    """Ordinary reads plus bounded pooled decoding for displays and analyses."""
    def load(path, chrom, start, end, **kwargs):
        return load_one(state, path, chrom, start, end, **kwargs)

    def load_many(paths, chrom, start, end, *, retain_packed=False, **kwargs):
        from services.background_work import is_interactive_read, is_speculative_read
        from services.read_stream import is_prefetch
        from services.read_sampling import active_sampler, estimate_reads
        from services.packed_reads import bounded_analysis
        workers = getattr(state, 'performance', {}).get('decode_workers', 1)
        if (workers <= 1 or len(paths) < 2 or active_sampler() is not None
                or is_prefetch() or is_speculative_read() or bounded_analysis.get()
                or not all(os.path.isfile(path) for path in paths)):
            return None
        options = [_bam_options(state, path, chrom, kwargs) for path in paths]
        if any(opt.get('circular') or opt.get('fetch_regions') for opt in options):
            return None
        estimates = [estimate_reads(path, chrom, start, end, chrom_map=opt.get('chrom_map'),
                                    contig_links=opt.get('contig_links')) or 0
                     for path, opt in zip(paths, options)]
        if sum(estimates) < 20000:
            return None
        # A few large analysis files already use within-file partitions. Keep
        # that path rather than replacing it with fewer one-file workers.
        if not is_interactive_read() and len(paths) < workers and max(estimates) >= 20000:
            return None
        if any(_bam_requires_wrap(path, chrom, opt) for path, opt in zip(paths, options)):
            return None
        from services.parallel_reads import parallel_bam_files
        return parallel_bam_files(paths, chrom, start, end,
            [{key: value for key, value in opt.items() if key != 'bam_handle_getter'} for opt in options], workers,
            retain_packed=retain_packed, estimated_total=sum(estimates) or None)

    load.load_many = load_many
    return load


def build_direct_bigbed_reads(bigbed_path, chrom, start, end, **kwargs):
    """Load BigBed compact reads without routing through server compatibility wrappers."""
    kwargs.setdefault("bigbed_handle_getter", get_bigbed_handle)
    kwargs.setdefault("overlay_type_detector", detect_overlay_type)
    return build_compact_reads_from_bigbed(bigbed_path, chrom, start, end, **kwargs)


def load_direct_bigbed_marks(bigbed_path, chrom, start, end, **kwargs):
    """Load BigBed modification marks without routing through compatibility wrappers."""
    kwargs.setdefault("bigbed_handle_getter", get_bigbed_handle)
    return load_methyl_from_bigbed(bigbed_path, chrom, start, end, **kwargs)


def unwrap_query_default(value, fallback):
    """Support tests that call route functions directly and omit Query defaults."""
    if hasattr(value, "default"):
        value = getattr(value, "default")
    return fallback if value is None else value


def query_bool(value, fallback: bool) -> bool:
    value = unwrap_query_default(value, fallback)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def query_int(value, fallback: int) -> int:
    value = unwrap_query_default(value, fallback)
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def available_layers_for_response(dataset, discovered_layers=None) -> Optional[list[str]]:
    """Return known layer names without forcing rich read payload construction."""
    names = set(discovered_layers or [])
    if dataset is not None:
        names.update(
            name
            for name, present in (getattr(dataset, "available_layers", {}) or {}).items()
            if present
        )
    return sorted(names) if names else None


def compact_reads_response(**kwargs) -> ORJSONResponse:
    """Build the compact-read payload and wrap it in the fast JSON response."""
    return ORJSONResponse(compact_reads_response_payload(**kwargs))
