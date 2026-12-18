"""Working-set construction and cache orchestration."""
from __future__ import annotations

from services.dataset_generation import dataset_generation
import os
import re
import time
import heapq
import threading
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from contextvars import ContextVar
from services.byte_cache import ByteCache
from services.read_columns import IntColumn
from services.packed_reads import pack_reads, PackedReads, PackedReadBuilder, bounded_analysis, compact_read_bounds
from typing import Callable, Iterable, Optional

from models.domain import WorkingSet
from services.circular_genome import (
    circular_chrom_size,
    circular_topology_token,
    circular_region_wraps,
    circular_view_segments,
    merge_compact_reads_by_id,
    shift_compact_read,
)
from services.diagnostics import env_flag_enabled, log_if_enabled
from services.read_quality_filters import active_quality_filters, apply_quality_filters, quality_filters_apply_to
from services.read_metrics import (
    DEFAULT_SAMPLE_SEED,
    compute_compact_metaprofile_payload,
    nuc_layer_duplicates_primary,
    normalize_sample_seed,
)
from services.read_selection import is_read_spanning, read_matches_id_filter, count_footprints


LayerKey = Optional[tuple[str, ...]]
WORKING_SET_DIAGNOSTICS_ENV = "FIBERBROWSER_WORKING_SET_DIAGNOSTICS"
BROAD_CACHE_SCHEMA_VERSION = 7  # 7: broad keys gain hide_uncalled (slot 11)
_BROAD_CACHE_SYNC_INIT_LOCK = threading.Lock()


def _broad_cache_sync(state) -> tuple[threading.RLock, dict[tuple, threading.Event]]:
    """Return per-session synchronization for broad-cache misses.

    Browser navigation can abort a fetch after FastAPI has dispatched its
    worker thread. A post-scan refresh followed immediately by navigation may
    therefore leave two requests decoding the same large BigBed companions.
    Keep unrelated datasets/regions parallel, but coalesce an identical miss
    so waiters reuse the first completed decode.
    """
    if not hasattr(state, "_broad_cache_lock"):
        with _BROAD_CACHE_SYNC_INIT_LOCK:
            if not hasattr(state, "_broad_cache_lock"):
                state._broad_cache_lock = threading.RLock()
                state._broad_cache_inflight = {}
    return state._broad_cache_lock, state._broad_cache_inflight


def layer_epoch(state, dataset_id: str, layer_key) -> tuple:
    """The epochs of the dataset's layers a load with ``layer_key`` carries (``invalidate_dataset_layer_caches`` moves
    them): taken when a load starts, a load whose layers changed meanwhile caches nothing."""
    from services.dataset_generation import layer_epochs
    epochs = layer_epochs(state, dataset_id)
    if not epochs:
        return ()
    return tuple(sorted((n, e) for n, e in epochs.items() if layer_key_includes(layer_key, n)))


def _store_broad_cache_entry(state, key: tuple, reads: list[dict], generation: Optional[int] = None,
                             epoch: Optional[tuple] = None):
    from services.read_sampling import decode_read_scope
    if decode_read_scope.get() is not None:
        return  # An explicit capped cohort must never populate an unfiltered key.
    # Packing can take time; don't hold the navigation cache lock while doing
    # it, and don't publish a cohort whose source changed during the work.
    retained = pack_reads(reads) if isinstance(state._broad_cache, ByteCache) else reads
    cache_lock, _inflight = _broad_cache_sync(state)
    with cache_lock:
        # Loaded for a source since replaced under the same ID: not cached.
        if generation is not None and dataset_generation(state, key[0]) != generation:
            return
        if epoch is not None and layer_epoch(state, key[0], broad_cache_layer_key(key)) != epoch:
            return  # its layers changed while it loaded (rows built with the old regularity / patches)
        state._broad_cache[key] = (retained, time.time())
        state._broad_cache.move_to_end(key)
        while not isinstance(state._broad_cache, ByteCache) and len(state._broad_cache) > getattr(state, "_broad_cache_max", 20):
            state._broad_cache.popitem(last=False)
    return retained


def _as_path_list(value) -> list[str]:
    """Normalize a companion_layers entry to a list of paths. Accepts the current
    list shape and the legacy single-string shape (older saved sessions)."""
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


DEFAULT_PREFETCH_MULTIPLIER = 10


def configured_prefetch_multiplier(state) -> int:
    """Cache neighboring windows in background work, never in a visible load."""
    from services.background_work import is_interactive_read
    from services.read_stream import is_prefetch
    if is_interactive_read() or is_prefetch():
        return 1
    config = getattr(state, "config", None) or {}
    try:
        value = int(config.get("prefetch_multiplier", DEFAULT_PREFETCH_MULTIPLIER))
    except (TypeError, ValueError, AttributeError):
        value = DEFAULT_PREFETCH_MULTIPLIER
    return max(1, value)


def working_set_diagnostics_enabled() -> bool:
    return env_flag_enabled(WORKING_SET_DIAGNOSTICS_ENV)


def log_working_set_diagnostic(message: str) -> None:
    log_if_enabled(WORKING_SET_DIAGNOSTICS_ENV, message)


def normalize_requested_layers(requested_layers: Optional[Iterable[str] | str]) -> tuple[str, ...]:
    """Normalize a user/request layer list into a stable tuple."""
    if requested_layers is None:
        return ()
    if isinstance(requested_layers, str):
        raw_names = requested_layers.split(",")
    else:
        raw_names = requested_layers
    return tuple(sorted({str(name).strip() for name in raw_names if str(name).strip()}))


def make_layer_key(include_layers: bool, requested_layers: Optional[Iterable[str] | str] = None) -> LayerKey:
    """Layer cache identity: () = no layers, None = all layers, tuple = subset."""
    normalized = normalize_requested_layers(requested_layers)
    if normalized:
        return normalized
    return None if include_layers else ()


def broad_cache_layer_key(broad_key: tuple) -> LayerKey:
    """Extract the layer key from old/new broad-cache keys."""
    if len(broad_key) <= 5:
        return None
    value = broad_key[5]
    if isinstance(value, bool):
        return None if value else ()
    if value is None:
        return None
    return normalize_requested_layers(value)


def broad_cache_legacy_layer_settings(broad_key: tuple) -> tuple[bool, int]:
    """Extract legacy-inference settings from old/new broad-cache keys."""
    if len(broad_key) > 8:
        return bool(broad_key[7]), int(broad_key[8] or 90)
    if len(broad_key) <= 7:
        return True, 90
    return bool(broad_key[6]), int(broad_key[7] or 90)


def broad_cache_min_footprints(broad_key: tuple) -> int:
    """Extract the whole-fiber footprint threshold from a broad-cache key."""
    return int(broad_key[9] or 0) if len(broad_key) > 9 else 0


def broad_cache_hide_uncalled(broad_key: tuple) -> bool:
    """Whether a broad-cache entry was loaded with "Hide reads without footprint
    calls" (bam_tags.read_has_footprint_calls); keys without it hid them (the default)."""
    return bool(broad_key[11]) if len(broad_key) > 11 else True


def effective_hide_uncalled(dataset, hide_uncalled: Optional[bool] = None) -> bool:
    """The uncalled-read filter a load applies (None: as the request asked, default
    hide; services/signal_evidence.request_hide_uncalled). BAM records only: BigBed
    rows are called by construction, so their loads always share the default key."""
    if hide_uncalled is None:
        from services.signal_evidence import request_hide_uncalled
        hide_uncalled = request_hide_uncalled()
    # Live-lift rows come from BAM records too (their source records' calls decide).
    return bool(hide_uncalled) or getattr(dataset, "data_type", None) not in ("bam", "bam_livelift")


def read_load_token(state, chrom: str, terminal_bp: Optional[int] = None, *, sample_level: int = 0) -> tuple:
    """Cache identity of how a contig's reads are loaded in this workspace: its
    topology (``circular_topology_token``) and the read-end footprint cutoff
    (``short_terminal_footprint_bp_for``). Every read cache keyed by the
    topology is keyed by this, so reads loaded under another setting (e.g. a
    load still running when it changed) are never served. ``terminal_bp``:
    the cutoff a load captured (default: the workspace's current one)."""
    from services.compact_read_loader import SHORT_TERMINAL_FOOTPRINT_BP, short_terminal_footprint_bp_for
    from services.signal_evidence import signal_filter_key
    from services.background_work import dataset_identity
    token = circular_topology_token(state, chrom)
    if str(chrom).startswith("meta:"):
        # A meta-locus contig's reads change with its view (More reads, Resample, refill): its generation.
        from services.meta_locus_jobs import meta_load_token
        token += meta_load_token(chrom)
    signal_key = signal_filter_key(state)
    if any(signal_key):
        token += ("signal", signal_key)
    # The request's read policy (duplicates / QC-fail shown, Min footprint quality): loads follow it
    # (_load_broad_reads), so it is part of every read cache keyed by this token. () at the default.
    from services.signal_evidence import read_policy_key
    policy = read_policy_key()
    if policy:
        token += ("policy", policy)
    sources = dataset_identity(state, getattr(state, "dataset_order", ()))
    if sources:
        token += ("sources", sources)
    if terminal_bp is None:
        terminal_bp = short_terminal_footprint_bp_for(state)
    # The default setting keeps the plain topology token.
    token = token if terminal_bp == SHORT_TERMINAL_FOOTPRINT_BP else token + ("terminal_fp", terminal_bp)
    # A sampled display load (services/read_sampling.py) is its own entry.
    from services.cluster_sample import cluster_sample_scope
    sample = cluster_sample_scope.get()
    if sample is not None:
        return token + ('cluster_sample_v1', sample.target, sample.fingerprint)
    if not sample_level or int(sample_level) <= 0:
        return token
    token += ("sample", int(sample_level))
    # Pinned reads outside the sample (a read gone to by name, in Low memory, which keeps
    # sampling) are parsed too (Sampler keep_ids): that load is its own entry, so a
    # load without them never serves the pinned request, nor the pinned one a plain view.
    from services.read_pins import current_pins
    from services.read_sampling import keeps
    outside = sorted(pin for pin in current_pins()
                     if not (keeps(pin, int(sample_level)) and keeps(re.sub(r"_\d+$", "", pin), int(sample_level))))
    return token + ("pins", tuple(outside)) if outside else token


def broad_cache_topology(broad_key: tuple) -> tuple:
    """The contig topology a broad-cache entry was loaded under. Keys without
    one predate circular wrapping (the schema bump drops any such entry that
    was really loaded), so they read as linear."""
    return broad_key[10] if len(broad_key) > 10 else ("linear",)


def ensure_broad_cache_schema(state) -> None:
    """Drop process-local read caches from older loader behavior after hot reload."""
    from services.sv_alleles import reference_identity
    reference = reference_identity(state)
    if (getattr(state, "_broad_cache_schema_version", None) == BROAD_CACHE_SCHEMA_VERSION
            and getattr(state, '_sv_reference_identity', (None, None)) == reference):
        return
    if hasattr(state, "_broad_cache"):
        state._broad_cache.clear()
    # A working-set entry is derived from a broad-cache payload. Clearing only
    # the broad tier can therefore keep serving a stale, layer-incomplete read
    # response until its independent timeout expires.
    if hasattr(state, "_working_set_cache"):
        state._working_set_cache.clear()
    state._broad_cache_schema_version = BROAD_CACHE_SCHEMA_VERSION
    state._sv_reference_identity = reference


def layer_key_has_payload(layer_key: LayerKey) -> bool:
    return layer_key is None or len(layer_key) > 0


def _expand_layer_aliases(names: Iterable[str]) -> set[str]:
    expanded = {str(name) for name in names}
    if "fire" in expanded:
        expanded.add("msp")
    if "msp" in expanded:
        expanded.add("fire")
    return expanded


#: Layers a load of every layer leaves out or fills only partly (services/nuc/layers.py): regularity patches are
#: computed only when a load names them, and regularity tiles only for a load naming nucreg (an all-layer load
#: uses cached tiles). Rows cached for every layer therefore never stand in for a request naming one of these.
NAMED_ONLY_LAYERS = frozenset({'nucreg', 'nucpatch'})


def layer_key_covers(cached_layer_key: LayerKey, requested_layer_key: LayerKey) -> bool:
    """Return True when cached layer payload can satisfy the requested payload."""
    if requested_layer_key == ():
        return True
    if cached_layer_key is None:
        return requested_layer_key is None or NAMED_ONLY_LAYERS.isdisjoint(requested_layer_key)
    if cached_layer_key == ():
        return requested_layer_key == ()
    if requested_layer_key is None:
        return False
    return _expand_layer_aliases(requested_layer_key).issubset(_expand_layer_aliases(cached_layer_key))


def layer_key_includes(layer_key: LayerKey, *names: str) -> bool:
    if layer_key is None:
        return True
    if layer_key == ():
        return False
    return bool(_expand_layer_aliases(names) & _expand_layer_aliases(layer_key))


def _derived_layer_paths_for_request(dataset, layer_key: LayerKey) -> list[str]:
    """Return derived-layer bundle paths needed by a layer request."""
    derived_layers = getattr(dataset, "derived_layers", {}) or {}
    if not derived_layers or layer_key == ():
        return []

    requested = None if layer_key is None else _expand_layer_aliases(layer_key)
    paths: list[str] = []
    seen = set()
    for layer_id, meta in derived_layers.items():
        if requested is not None and layer_id not in requested:
            continue
        meta = meta or {}
        for path in meta.get("bundle_paths") or [meta.get("bundle_path") or meta.get("path")]:
            if not path or path in seen:
                continue
            paths.append(path)
            seen.add(path)
    return paths


def _merge_layer_reads_into_reads(
    reads: list[dict],
    layer_reads: list[dict],
    *,
    append_unmatched: bool = False,
) -> int:
    """Merge sidecar layer payloads into compact reads by id.

    ``append_unmatched`` retains valid layer-only molecules when companion and
    primary BigBeds do not contain identical row sets.
    """
    if not layer_reads:
        return 0
    by_id = {read.get("id"): read for read in reads}
    matched = 0
    for layer_read in layer_reads:
        target = by_id.get(layer_read.get("id"))
        if target is None:
            if append_unmatched:
                reads.append(layer_read)
                by_id[layer_read.get("id")] = layer_read
            continue
        layers = layer_read.get("layers") or {}
        if not layers:
            continue
        target_layers = target.setdefault("layers", {})
        target_layers.update(layers)
        matched += 1
    return matched


def declared_bigbed_msp_paths(dataset) -> list[str]:
    """Return only explicitly registered MSP/FIRE BigBed paths."""
    companions = getattr(dataset, "companion_layers", {}) or {}
    paths: list[str] = []
    for layer_name in ("msp", "fire"):
        paths.extend(_as_path_list(companions.get(layer_name)))
    if str(getattr(dataset, "layer_type", "") or "").lower() in {"msp", "fire"}:
        paths.extend(_as_path_list(getattr(dataset, "paths", ()) or ()))

    unique: list[str] = []
    seen = set()
    for path in paths:
        if path in seen:
            continue
        unique.append(path)
        seen.add(path)
    return unique


def _has_msp_payload(reads: Iterable[dict]) -> bool:
    for read in reads:
        layers = read.get("layers") or {}
        for layer_name in ("msp", "fire"):
            if ((layers.get(layer_name) or {}).get("intervals") or []):
                return True
    return False


def layer_key_for_quality_filters(layer_key: LayerKey, quality_filters: Iterable[dict], *,
                                  expand_wildcard: bool = True) -> LayerKey:
    """Ensure quality-filtered layers are loaded without forcing all layers.

    ``expand_wildcard=False`` (the read display): a wildcard filter applies to the layers requested, and loads no
    others (it doesn't decide which layers a display shows)."""
    needed: set[str] = set()
    for filt in quality_filters or []:
        if filt.get("min_value", 0) <= 0:
            continue
        layer = str(filt.get("layer", "*") or "*")
        if layer == "*" and not expand_wildcard:
            continue
        if layer == "*":
            # Every layer, unless the request names on-demand layers (NAMED_ONLY_LAYERS): a load of every layer
            # never computes them, so the named layers stay (a wildcard filter applies to the layers loaded).
            if layer_key and not NAMED_ONLY_LAYERS.isdisjoint(_expand_layer_aliases(layer_key)):
                return layer_key
            return None
        needed.update(_expand_layer_aliases([layer]))

    if not needed:
        return layer_key
    if layer_key is None:
        return None
    if layer_key == ():
        return tuple(sorted(needed))
    return tuple(sorted(_expand_layer_aliases(layer_key) | needed))


def make_quality_key(quality_filters: Iterable[dict]) -> tuple:
    """Build the cache-key fragment for active quality filters."""
    return tuple(
        (
            f.get("layer", "*"),
            f.get("quality_name", ""),
            f.get("min_value", 0),
        )
        for f in quality_filters
    )


def _sampled_entry_with_reads(state, dataset, dataset_id, chrom, start, end, read_ids, include_methylation,
                              layer_key, now, *, include_layer_qualities, infer_legacy_layers, legacy_nuc_min_size,
                              min_footprints, terminal_bp, hide_uncalled=True):
    """The read display's sampled load of this view (services/read_sampling.py), when
    every read asked about is in its sample: an analysis of the reads a panel shows
    reuses what the display loaded instead of loading every read. (None, None) otherwise."""
    from services.read_sampling import sample_level
    from services.cluster_sample import assigned_cluster_scope
    level = sample_level(state, dataset, chrom, start, end)
    ids = {str(read_id) for read_id in read_ids}
    if not ids:
        return None, None
    token = read_load_token(state, chrom, terminal_bp, sample_level=level)
    base_token = read_load_token(state, chrom, terminal_bp)
    # Only a load under the same Min footprints serves (3.1.3): a name in a stricter load does not prove every
    # record of that name is in it (another record of the name may have fewer calls).
    cache_lock, _inflight = _broad_cache_sync(state)
    with cache_lock:
        # A follow-up on explicitly assigned fibers may reuse the early
        # clustering cohort too. Its fingerprint can never serve a full query.
        tokens = ([token] if level else []) + (list(dict.fromkeys(
            broad_cache_topology(k) for k in state._broad_cache
            if k and k[0] == dataset_id and len(broad_cache_topology(k)) >= 3
            and broad_cache_topology(k)[-3] == 'cluster_sample_v1'
            and broad_cache_topology(k)[:-3] == base_token)) if assigned_cluster_scope.get() else [])
        floors = [min_footprints]
    for token in tokens:
        for floor in floors:
            reads, key = find_broad_cache_entry(
                state, dataset_id, chrom, start, end, include_methylation, layer_key, now,
                include_layer_qualities=include_layer_qualities, infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size, min_footprints=floor, load_token=token,
                hide_uncalled=hide_uncalled,
            )
            if reads is None:
                continue
            have = set()
            exact_ids = len(token) >= 3 and token[-3] == 'cluster_sample_v1'
            if getattr(dataset, "data_type", None) == "bam_livelift":
                from services.lift.cohort import analysis_id
                names = (key for r in reads for key in (r.get("id", ""), analysis_id(r, dataset.live_lift.settings)))
            else:
                names = reads.read_ids() if isinstance(reads, PackedReads) else (str(r.get("id", "")) for r in reads)
            for read_id in names:
                have.add(read_id)
                if not exact_ids:
                    have.add(re.sub(r"_\d+$", "", read_id))
            if ids <= have:
                return reads, key
    return None, None


sampled_entry_with_reads = _sampled_entry_with_reads


def make_working_cache_key(
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    min_footprints: int,
    max_working_reads: int,
    include_methylation: bool,
    layer_key: LayerKey,
    quality_filters: Iterable[dict],
    sample_seed: str = "",
    infer_legacy_layers: bool = True,
    legacy_nuc_min_size: int = 90,
    include_layer_qualities: bool = True,
    topology: Optional[tuple] = None,
    hide_uncalled: bool = True,
) -> tuple:
    """Cache identity for viewport-adjusted working sets."""
    return (
        dataset_id,
        chrom,
        start,
        end,
        bool(spanning),
        int(min_footprints or 0),
        int(max_working_reads or 0),
        bool(include_methylation),
        layer_key,
        bool(include_layer_qualities),
        make_quality_key(quality_filters),
        normalize_sample_seed(sample_seed),
        bool(infer_legacy_layers),
        int(legacy_nuc_min_size or 90),
        topology,
        bool(hide_uncalled),
    )


def find_broad_cache_entry(
    state,
    dataset_id,
    chrom,
    start,
    end,
    include_methylation,
    layer_key,
    now,
    *,
    include_layer_qualities: bool = True,
    infer_legacy_layers: bool = True,
    legacy_nuc_min_size: int = 90,
    min_footprints: int = 0,
    load_token: Optional[tuple] = None,
    hide_uncalled: bool = True,
):
    ensure_broad_cache_schema(state)
    # Lookup, expiry and LRU updates share the per-state lock with stores and
    # invalidation: two requests pruning the same expired entry must not both
    # delete it. Re-entrant, so the singleflight caller (already holding it) is fine.
    cache_lock, _inflight = _broad_cache_sync(state)
    with cache_lock:
        return _find_broad_cache_entry_locked(
            state, dataset_id, chrom, start, end, include_methylation, layer_key, now,
            include_layer_qualities=include_layer_qualities,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=min_footprints,
            load_token=load_token,
            hide_uncalled=hide_uncalled,
        )


def _find_broad_cache_entry_locked(
    state,
    dataset_id,
    chrom,
    start,
    end,
    include_methylation,
    layer_key,
    now,
    *,
    include_layer_qualities: bool = True,
    infer_legacy_layers: bool = True,
    legacy_nuc_min_size: int = 90,
    min_footprints: int = 0,
    load_token: Optional[tuple] = None,
    hide_uncalled: bool = True,
):
    all_reads = None
    broad_cache_key = None
    best_span = None
    timeout = getattr(state, "_broad_cache_timeout", 300)
    # Reads loaded while the contig had another topology are not these reads.
    topology = load_token if load_token is not None else read_load_token(state, chrom)

    for broad_key, (cached_reads, timestamp) in list(state._broad_cache.items()):
        ds_id, bc_chrom, bc_start, bc_end = broad_key[:4]
        bc_include_methylation = broad_key[4] if len(broad_key) > 4 else True
        bc_layer_key = broad_cache_layer_key(broad_key)
        bc_include_layer_qualities = True
        if len(broad_key) > 8:
            bc_include_layer_qualities = bool(broad_key[6])
        bc_infer_legacy_layers, bc_legacy_nuc_min_size = broad_cache_legacy_layer_settings(broad_key)
        bc_min_footprints = broad_cache_min_footprints(broad_key)
        if ds_id != dataset_id or bc_chrom != chrom:
            continue
        if broad_cache_topology(broad_key) != topology:
            continue
        if (
            bc_infer_legacy_layers != bool(infer_legacy_layers)
            or bc_legacy_nuc_min_size != int(legacy_nuc_min_size or 90)
            or bc_min_footprints != int(min_footprints or 0)
            or broad_cache_hide_uncalled(broad_key) != bool(hide_uncalled)
        ):
            continue
        if include_methylation and not bc_include_methylation:
            continue
        if include_layer_qualities and not bc_include_layer_qualities:
            continue
        if not layer_key_covers(bc_layer_key, layer_key):
            continue
        if timeout is not None and now - timestamp > timeout:
            state._broad_cache.pop(broad_key, None)
            continue
        if bc_start <= start and bc_end >= end:
            span = bc_end - bc_start
            if best_span is not None and span >= best_span:
                continue
            all_reads = cached_reads
            broad_cache_key = broad_key
            best_span = span

    if broad_cache_key is not None and broad_cache_key in state._broad_cache:
        state._broad_cache.move_to_end(broad_cache_key)

    return all_reads, broad_cache_key


_find_broad_cache_entry = find_broad_cache_entry


def _load_broad_reads(
    *,
    dataset,
    dataset_id: str,
    chrom: str,
    broad_start: int,
    broad_end: int,
    broad_width: int,
    include_methylation: bool,
    layer_key: LayerKey,
    include_layer_qualities: bool,
    build_bam_reads: Callable,
    build_bigbed_reads: Callable,
    load_bigbed_marks: Callable,
    infer_legacy_layers: bool = True,
    legacy_nuc_min_size: int = 90,
    min_footprints: int = 0,
    ml_threshold: int = 125,
    bam_read_options: Optional[dict] = None,
    bigbed_read_options: Optional[dict] = None,
    short_terminal_footprint_bp: Optional[int] = None,
    sample_level: int = 0,
    hide_uncalled: bool = True,
) -> list[dict]:
    """Load reads with every layer source the dataset has (companions, derived
    sidecars, marks). ``bam_read_options`` / ``bigbed_read_options`` pass the
    direct path's extra display options (CIGAR, terminal gaps, duplicates,
    footprint quality) to the primary loads. ``short_terminal_footprint_bp``:
    the read-end footprint cutoff, captured once for the whole load (default:
    each loader's own)."""
    mark_mode = "with marks" if include_methylation else "intervals only"
    include_layers = layer_key_has_payload(layer_key)
    requested_layers = None if layer_key is None else layer_key
    layer_mode = (
        "with all layers"
        if layer_key is None
        else f"with layers={','.join(layer_key)}"
        if layer_key
        else "primary intervals"
    )
    log_working_set_diagnostic(
        f"  Broad cache MISS: {dataset_id} loading {chrom}:{broad_start}-{broad_end} "
        f"({broad_width}bp, {mark_mode}, {layer_mode})"
    )

    terminal_option = (
        {} if short_terminal_footprint_bp is None
        else {"short_terminal_footprint_bp": int(short_terminal_footprint_bp)}
    )
    # The read track's read policy, as the request asked (duplicates / QC-fail shown, Min footprint quality on BAM
    # footprints): an analysis load holds the reads the display shows (part of read_load_token). Explicit display
    # options win.
    from services.signal_evidence import request_include_duplicates, request_include_qcfail, request_min_fp_quality
    policy_options = dict(include_duplicates=request_include_duplicates(), include_qcfail=request_include_qcfail())
    bigbed_read_options = {**policy_options, **(bigbed_read_options or {})}
    # Hide terminal gaps / Max gap, as the request gave it: explicit, so the meta-locus decode, worker processes and the
    # lifted compose key and apply it (audit 63 B-3).
    from services.signal_evidence import given_max_terminal_gap
    gap = given_max_terminal_gap()
    gap_option = {} if gap is None else {"terminal_gap_rule": gap}
    bam_read_options = {**policy_options, "min_fp_quality": request_min_fp_quality(), **gap_option,
                        **(bam_read_options or {})}
    if str(chrom).startswith("meta:"):
        # A meta-locus's virtual contig (services/meta_locus_jobs): the pool's current view, decoded with these
        # options and the display's read filters, relative to broad_start like any load.
        from services.meta_locus_jobs import meta_broad_reads
        return meta_broad_reads(dataset_id, chrom, broad_start, broad_end, dict(
            include_methylation=include_methylation, ml_threshold=ml_threshold, include_layers=include_layers,
            requested_layers=requested_layers, include_layer_qualities=include_layer_qualities,
            infer_legacy_layers=infer_legacy_layers, legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=min_footprints, hide_uncalled=bool(hide_uncalled), **terminal_option,
            **(bam_read_options or {})))
    if dataset.data_type == "bam_livelift":
        # Source records lifted onto this region, with an explicit sampler for
        # deep display views. Broad rows remain free of display/haplotype rules.
        from services.lift.reads import lifted_reads_for_region
        from services.read_sampling import SampledReads, Sampler
        from services.read_pins import current_pins
        pins = current_pins()
        from services.read_sampling import decode_read_scope
        scope = decode_read_scope.get()
        sampler = Sampler(sample_level or 1, keep_ids=set(pins) | {re.sub(r'_\d+$', '', p) for p in pins}, **(scope or {})) if sample_level or scope is not None else None
        rows = lifted_reads_for_region(dataset, chrom, broad_start, broad_end, dict(
            include_methylation=include_methylation, ml_threshold=ml_threshold, include_layers=include_layers,
            insertion_ids=[], requested_layers=requested_layers, include_layer_qualities=include_layer_qualities,
            infer_legacy_layers=infer_legacy_layers, legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=min_footprints, hide_uncalled=bool(hide_uncalled), **terminal_option,
            **(bam_read_options or {})), sampler=sampler)
        if sampler is not None:
            # Explicit lift sampling records extents on the target, already
            # absolute; adding broad_start here would shift them a second time.
            rows = SampledReads(rows, level=sampler.level, estimated=True, skipped_starts=sampler.skipped_starts,
                                skipped_ends=sampler.skipped_ends, kept_starts=sampler.kept_starts,
                                kept_ends=sampler.kept_ends)
        return rows
    if dataset.data_type == "bam":
        from services.read_sampling import SampledReads, Sampler, sampling
        # A sampled display load parses only the reads whose name hash is in
        # the sample (services/read_sampling.py); the others leave their extent.
        from services.read_pins import current_pins
        pins = current_pins()
        keep_ids = set(pins) | {re.sub(r'_\d+$', '', pin) for pin in pins}
        from services.read_sampling import decode_read_scope
        scope = decode_read_scope.get()
        from services.cluster_sample import cluster_sample_scope
        cluster_sample = cluster_sample_scope.get()
        if cluster_sample is not None:
            scope = dict(only_ids=cluster_sample.names, exact_ids=True)
        sampler = Sampler(sample_level or 1, keep_ids=keep_ids, **(scope or {})) if sample_level or scope is not None else None
        derived_paths = _derived_layer_paths_for_request(dataset, layer_key) if include_layers else []
        # Only this source shape can retain packed blocks without a later
        # sidecar merge mutating the decoded read dictionaries.
        retain_blocks = (bounded_analysis.get() and sampler is None and len(dataset.paths) == 1
                         and not derived_paths)
        all_reads = []
        with sampling(sampler):
            options = dict(
                    include_methylation=include_methylation,
                    ml_threshold=ml_threshold,
                    include_layers=include_layers,
                    requested_layers=requested_layers,
                    include_layer_qualities=include_layer_qualities,
                    infer_legacy_layers=infer_legacy_layers,
                    legacy_nuc_min_size=legacy_nuc_min_size,
                    min_footprints=min_footprints,
                    hide_uncalled=bool(hide_uncalled),
                    **terminal_option,
                    **{"spanning_only": False, "min_fp_quality": 0, **(bam_read_options or {})},
            )
            load_many = getattr(build_bam_reads, 'load_many', None)
            pooled = (load_many(dataset.paths, chrom, broad_start, broad_end,
                                retain_packed=not derived_paths, **options)
                      if callable(load_many) and sampler is None else None)
            for bam_path in ([] if pooled is not None else dataset.paths):
                reads = build_bam_reads(bam_path, chrom, broad_start, broad_end, **options)
                if retain_blocks:
                    all_reads = reads
                else:
                    all_reads.extend(reads)
            if pooled is not None:
                all_reads = pooled
        if getattr(dataset, "molecule_groups", None):
            from services.differences.native import qualified_display_rows
            all_reads = qualified_display_rows(all_reads, dataset)
        if sampler is not None:
            all_reads = SampledReads(all_reads, level=sampler.level, skipped_starts=sampler.skipped_starts,
                                     skipped_ends=sampler.skipped_ends, kept_starts=sampler.kept_starts,
                                     kept_ends=sampler.kept_ends)
            log_working_set_diagnostic(
                f"  Sampled load: kept {len(all_reads)} reads, skipped {len(sampler.skipped_starts)} "
                f"(level {sampler.level})"
            )
        if derived_paths:
            layer_reads = build_bigbed_reads(
                derived_paths,
                chrom,
                broad_start,
                broad_end,
                spanning_only=False,
                include_methylation=False,
                ml_threshold=125,
                include_layers=True,
                requested_layers=requested_layers,
                include_layer_qualities=include_layer_qualities,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                # Sidecar rows hold extra layers, not the read's own calls.
                short_terminal_footprint_bp=0,
            )
            matched = _merge_layer_reads_into_reads(all_reads, layer_reads)
            if matched:
                log_working_set_diagnostic(
                    f"  Derived layers: matched {matched}/{len(layer_reads)} sidecar rows "
                    f"from {len(derived_paths)} bundle(s)"
                )
        from services.background_work import is_interactive_read
        if is_interactive_read() and isinstance(all_reads, list):
            # Native display caches can use row format 2 too: arrays avoid
            # retaining and sizing a Python object for every coordinate, and
            # the viewport projector already handles their numeric columns.
            from services.compact_read_loader import _lift_columns
            for read in all_reads:
                _lift_columns(read)
        return all_reads

    from services.signal_evidence import signal_keeps
    if not signal_keeps(None):
        return []
    companion_types = {"footprint", "tf", "msp", "fire"}
    if layer_key is not None:
        requested_set = set(layer_key)
        companion_types = {
            layer
            for layer in companion_types
            if (
                layer in requested_set
                or (layer == "footprint" and "nuc" in requested_set)
                or (layer == "msp" and "fire" in requested_set)
                or (layer == "fire" and "msp" in requested_set)
            )
        }
    # companion_layers maps a layer type -> list of files (one per merged sample).
    # Tolerate the legacy single-string shape from older saved sessions.
    companion_path_set = {
        p for paths in dataset.companion_layers.values() for p in _as_path_list(paths)
    }
    primary_paths = [
        path for path in dataset.paths
        if path not in companion_path_set
    ] or list(dataset.paths)
    layer_companion_paths = [
        p
        for ctype, paths in dataset.companion_layers.items()
        if ctype in companion_types
        for p in _as_path_list(paths)
    ] if include_layers else []
    if include_layers:
        layer_companion_paths.extend(_derived_layer_paths_for_request(dataset, layer_key))
    paths_to_load = []
    seen_paths = set()
    from services.fiberhmm_variant_layers import span_reads_for_rows, strip_variant_paths
    # FiberHMM var / sv bigBeds are companions read on request, never footprint rows.
    for path in strip_variant_paths(list(primary_paths) + layer_companion_paths):
        if path in seen_paths:
            continue
        paths_to_load.append(path)
        seen_paths.add(path)
    if not paths_to_load:
        # Only variant layers in this dataset: their reads as plain spans.
        return span_reads_for_rows(dataset, chrom, broad_start, broad_end)
    gap_rejected_ids: set = set()   # molecules the terminal-gap rule left out (the recovery below never re-adds them)
    all_reads = build_bigbed_reads(
        paths_to_load,
        chrom,
        broad_start,
        broad_end,
        include_methylation=False,
        ml_threshold=ml_threshold,
        include_layers=include_layers,
        requested_layers=requested_layers,
        include_layer_qualities=include_layer_qualities,
        infer_legacy_layers=infer_legacy_layers,
        legacy_nuc_min_size=legacy_nuc_min_size,
        min_footprints=min_footprints,
        terminal_gap_rejected_out=gap_rejected_ids,
        **terminal_option,
        **{"spanning_only": False, **(bigbed_read_options or {})},
    )

    # A combined footprint + TF + MSP load should contain the explicitly
    # requested accessibility layer. Some heterogeneous/merged BigBed groups
    # can nevertheless return TF rows while dropping all MSP rows during the
    # multi-file merge. Probe only the declared MSP/FIRE sidecars in isolation
    # and hydrate them by molecule id. This is an integrity recovery, not
    # legacy gap inference, and also fixes FIRE rendering outside analysis.
    declared_msp_paths = declared_bigbed_msp_paths(dataset)
    if (
        include_layers
        and layer_key_includes(layer_key, "msp", "fire")
        and declared_msp_paths
        and not _has_msp_payload(all_reads)
    ):
        recovered_reads = build_bigbed_reads(
            declared_msp_paths,
            chrom,
            broad_start,
            broad_end,
            spanning_only=False,
            include_methylation=False,
            ml_threshold=125,
            hide_terminal_gaps=False,
            terminal_gap_threshold=0,
            terminal_gap_rule=0,   # layer rows merged into the reads loaded under the read policy
            include_layers=True,
            requested_layers=("msp", "fire"),
            include_layer_qualities=include_layer_qualities,
            infer_legacy_layers=False,
            legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=0,
        )
        before_count = len(all_reads)
        # A molecule the read policy's terminal-gap rule left out is not added back by its MSP rows (Codex r10 H10).
        recovered_reads = [r for r in recovered_reads if r.get("id") not in gap_rejected_ids]
        matched = _merge_layer_reads_into_reads(
            all_reads,
            recovered_reads,
            append_unmatched=True,
        )
        recovered_calls = sum(
            len(((read.get("layers") or {}).get("msp") or {}).get("intervals") or [])
            + len(((read.get("layers") or {}).get("fire") or {}).get("intervals") or [])
            for read in recovered_reads
        )
        log_working_set_diagnostic(
            f"  MSP integrity recovery: checked {len(declared_msp_paths)} declared "
            f"sidecar(s), loaded {len(recovered_reads)} reads/{recovered_calls} spans, "
            f"matched {matched}, appended {len(all_reads) - before_count}"
        )

    # DddA mCG spans (ddda_mcg) live in the m5c BigBed next to native 5mC
    # calls; load them as a layer when asked for (the m5c marks themselves
    # come with the other marks below).
    m5c_span_paths = [p for p in _as_path_list(dataset.companion_layers.get("m5c")) if p not in seen_paths]
    if (
        include_layers
        and m5c_span_paths
        and (getattr(dataset, "available_layers", None) or {}).get("ddda_mcg")
        and layer_key_includes(layer_key, "ddda_mcg")
    ):
        span_reads = build_bigbed_reads(
            m5c_span_paths,
            chrom,
            broad_start,
            broad_end,
            spanning_only=False,
            include_methylation=False,
            ml_threshold=125,
            hide_terminal_gaps=False,
            terminal_gap_threshold=0,
            terminal_gap_rule=0,   # layer rows merged into the reads loaded under the read policy
            include_layers=True,
            requested_layers=("ddda_mcg",),
            include_layer_qualities=False,
            infer_legacy_layers=False,
            legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=0,
        )
        span_reads = [
            {"id": read.get("id"), "layers": {"ddda_mcg": read["layers"]["ddda_mcg"]}}
            for read in span_reads
            if (read.get("layers") or {}).get("ddda_mcg")
        ]
        matched = _merge_layer_reads_into_reads(all_reads, span_reads)
        log_working_set_diagnostic(
            f"  ddda_mcg spans: {len(span_reads)} reads from {len(m5c_span_paths)} m5c file(s), matched {matched}"
        )

    if not include_methylation:
        return all_reads

    companion_plan = [
        ("m6a", "methyl_m6a", _as_path_list(dataset.companion_layers.get("m6a") or dataset.companion_layers.get("mod"))),
        ("m5c", "methyl_m5c", _as_path_list(dataset.companion_layers.get("m5c"))),
        ("deam", "deam", _as_path_list(dataset.companion_layers.get("deam"))),
    ]
    # Reads of a multi-sample merge carry their sample (``bigbed_sample``); a
    # mark file goes to the reads of its own sample, so two samples' molecules
    # that share a read name keep their own marks.
    from services.compact_read_loader import bigbed_sample_key
    reads_by_id: dict[str, list[dict]] = {}
    for read in all_reads:
        reads_by_id.setdefault(read["id"], []).append(read)
    for comp_type, read_field, comp_paths in companion_plan:
        for comp_path in comp_paths:
            marks = load_bigbed_marks(comp_path, chrom, broad_start, broad_end, layer_type=comp_type)
            if not marks:
                continue
            comp_sample = bigbed_sample_key(comp_path)
            matched = 0
            for read_id, data in marks.items():
                if not data:
                    continue
                for read in companion_mark_targets(reads_by_id.get(read_id) or [], comp_sample):
                    read[read_field] = data
                    matched += 1
            if matched:
                log_working_set_diagnostic(
                    f"  Companion {comp_type}: matched {matched}/{len(marks)} reads "
                    f"from {os.path.basename(comp_path)}"
                )

    for read in all_reads:
        if read.get("methyl_m6a"):
            read["methyl"] = read["methyl_m6a"]
        elif read.get("methyl_m5c"):
            read["methyl"] = read["methyl_m5c"]
        elif read.get("deam"):
            read["methyl"] = [e[0] for e in read["deam"]]

    return all_reads


def companion_mark_targets(candidates: list[dict], comp_sample: str) -> list[dict]:
    """The reads a companion mark file's record for one read name belongs to.

    Unmerged or single-sample reads carry no sample: the name alone decides.
    Otherwise the reads of the file's own sample; failing that (a file named
    for no loaded sample), the one read of that name, if only one exists.
    """
    if not any(read.get("bigbed_sample") for read in candidates):
        return candidates
    own = [read for read in candidates if read.get("bigbed_sample") == comp_sample]
    if own:
        return own
    return candidates if len(candidates) == 1 else []


def _load_and_cache_broad_reads_singleflight(
    state,
    *,
    dataset,
    dataset_id: str,
    chrom: str,
    viewport_start: int,
    viewport_end: int,
    broad_start: int,
    broad_end: int,
    broad_width: int,
    include_methylation: bool,
    layer_key: LayerKey,
    include_layer_qualities: bool,
    build_bam_reads: Callable,
    build_bigbed_reads: Callable,
    load_bigbed_marks: Callable,
    infer_legacy_layers: bool,
    legacy_nuc_min_size: int,
    min_footprints: int,
    short_terminal_footprint_bp: Optional[int] = None,
    sample_level: int = 0,
    hide_uncalled: bool = True,
) -> tuple[list[dict], tuple]:
    """Load one broad-cache miss while identical concurrent callers wait.

    ``sample_level``: a sampled display load (services/read_sampling.py); its
    level is part of the load token, so it never serves (or is served by) a
    load of every read.

    The event is scoped to the exact broad decode, while the cache recheck also
    accepts any compatible covering entry completed by another request.
    """
    # One read-end cutoff for the key, the lookup and every file of the load.
    if short_terminal_footprint_bp is None:
        from services.compact_read_loader import short_terminal_footprint_bp_for
        short_terminal_footprint_bp = short_terminal_footprint_bp_for(state)
    load_token = read_load_token(state, chrom, short_terminal_footprint_bp, sample_level=sample_level)
    exact_key = (
        dataset_id,
        chrom,
        broad_start,
        broad_end,
        bool(include_methylation),
        layer_key,
        bool(include_layer_qualities),
        bool(infer_legacy_layers),
        int(legacy_nuc_min_size or 90),
        int(min_footprints or 0),
        # Taken before the load: a topology (or read-end footprint setting)
        # change during it leaves an entry consistent with what it was loaded under.
        load_token,
        bool(hide_uncalled),
    )
    cache_lock, inflight = _broad_cache_sync(state)
    # The ID's current source: waiters on a load for an older source don't share it.
    generation = dataset_generation(state, dataset_id)
    epoch = layer_epoch(state, dataset_id, layer_key)
    from services.read_stream import is_prefetch
    # A foreground request must never wait for a speculative worker that is
    # paused to give that very request priority. Completed entries are shared.
    # (A load started before its layers changed is not joined: ``epoch``.)
    inflight_key = exact_key + (("generation", generation), ("prefetch", is_prefetch()), ("layers", epoch))

    from services.background_work import checkpoint
    while True:
        checkpoint()
        with cache_lock:
            cached_reads, cached_key = find_broad_cache_entry(
                state,
                dataset_id,
                chrom,
                viewport_start,
                viewport_end,
                include_methylation,
                layer_key,
                time.time(),
                include_layer_qualities=include_layer_qualities,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                min_footprints=min_footprints,
                load_token=load_token,
                hide_uncalled=hide_uncalled,
            )
            if cached_reads is not None and cached_key is not None:
                return cached_reads, cached_key

            event = inflight.get(inflight_key)
            owner = event is None
            if owner:
                event = threading.Event()
                inflight[inflight_key] = event

        if not owner:
            # A background job whose clients left stops waiting too (services/background_work.py).
            while not event.wait(0.25):
                checkpoint()
            continue

        try:
            loaded_reads = _load_broad_reads(
                dataset=dataset,
                dataset_id=dataset_id,
                chrom=chrom,
                broad_start=broad_start,
                broad_end=broad_end,
                broad_width=broad_width,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=include_layer_qualities,
                build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads,
                load_bigbed_marks=load_bigbed_marks,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                min_footprints=min_footprints,
                short_terminal_footprint_bp=short_terminal_footprint_bp,
                sample_level=sample_level,
                hide_uncalled=hide_uncalled,
            )
            retained = _store_broad_cache_entry(state, exact_key, loaded_reads, generation, epoch)
            log_working_set_diagnostic(
                f"  Broad cache stored: {dataset_id} {len(loaded_reads)} reads"
            )
            return retained if retained is not None else loaded_reads, exact_key
        finally:
            with cache_lock:
                if inflight.pop(inflight_key, None) is event:
                    event.set()


def geometry_filter(layer_key: LayerKey):
    """Which geometry groups of a cached read (packed_reads.read_geometry_groups) a request with ``layer_key``
    shows: its own intervals always, FIRE calls and each layer as the projection keeps them. None: all."""
    if layer_key is None:
        return None

    def include(name: str) -> bool:
        if name in ('intervals', 'live_lift'):
            return True
        if name == 'fire':
            return layer_key_includes(layer_key, 'fire', 'msp')
        return layer_key_has_payload(layer_key) and layer_key_includes(layer_key, name)
    return include


def _read_viewport_bounds(read: dict, viewport_offset: int, region_width: int,
                          layer_key: LayerKey = None) -> Optional[tuple[int, int, bool]]:
    # An offscreen call beyond a deletion or a distant layer must not extend
    # this view's read across an empty edge. Count the same geometry a cold,
    # viewport-sized load would retain: only the layers this request shows (a
    # broad load cached for more layers is reused for fewer).
    absolute_bounds = compact_read_bounds(read, viewport_offset, viewport_offset + region_width,
                                          include=geometry_filter(layer_key))
    if absolute_bounds is None:
        return None

    read_start = absolute_bounds[0] - viewport_offset
    read_end = absolute_bounds[1] - viewport_offset
    if read_end <= 0 or read_start >= region_width:
        return None

    spanning = read_start <= 0 and read_end >= region_width
    if read.get("live_lift"):
        from services.lift.reads import body_spans_view
        spanning = body_spans_view(read["live_lift"], viewport_offset, viewport_offset + region_width)
    return read_start, read_end, spanning


def _absolute_read_bounds(read: dict) -> Optional[tuple[int, int]]:
    return compact_read_bounds(read)


def _broad_read_signature(all_reads: list[dict]) -> tuple:
    if not all_reads:
        return (0, None, None, None, None)
    first = all_reads[0]
    last = all_reads[-1]
    return (
        len(all_reads),
        first.get("id"),
        _absolute_read_bounds(first),
        last.get("id"),
        _absolute_read_bounds(last),
    )


def _get_broad_read_index(state, all_reads: list[dict]):
    """Return an LRU-cached read-bounds index for a broad-cache read list."""
    cache = getattr(state, "_broad_read_index_cache", None)
    if cache is None:
        cache = OrderedDict()
        state._broad_read_index_cache = cache

    cache_key = id(all_reads)
    signature = _broad_read_signature(all_reads)
    cached = cache.get(cache_key)
    if cached and cached[0] == signature:
        cache.move_to_end(cache_key)
        return cached[1]

    bounds: dict[int, tuple[int, int]] = {}
    start_items: list[tuple[int, int]] = []
    end_items: list[tuple[int, int]] = []
    for idx, read in enumerate(all_reads):
        read_bounds = _absolute_read_bounds(read)
        if read_bounds is None:
            continue
        read_start, read_end = read_bounds
        bounds[idx] = read_bounds
        start_items.append((read_start, idx))
        end_items.append((read_end, idx))

    start_items.sort()
    end_items.sort()
    index = (
        bounds,
        tuple(item[0] for item in start_items),
        tuple(item[1] for item in start_items),
        tuple(item[0] for item in end_items),
        tuple(item[1] for item in end_items),
    )
    cache[cache_key] = (signature, index)
    cache.move_to_end(cache_key)

    max_entries = max(8, int(getattr(state, "_broad_cache_max", 20) or 20) * 2)
    while not isinstance(cache, ByteCache) and len(cache) > max_entries:
        cache.popitem(last=False)
    return index


def iter_broad_read_overlaps(state, all_reads: list[dict], start: int, end: int):
    """Yield indexed broad-cache reads with cached bounds overlapping a viewport."""
    if isinstance(all_reads, PackedReads):
        yield from all_reads.overlapping(start, end)
        return
    if not all_reads:
        return

    bounds, start_values, start_order, end_values, end_order = _get_broad_read_index(state, all_reads)
    valid_count = len(start_order)
    if valid_count == 0:
        return

    start_cut = bisect_left(start_values, end)
    end_cut = bisect_right(end_values, start)
    candidate_indices = []
    if start_cut <= valid_count - end_cut:
        for pos in range(start_cut):
            idx = start_order[pos]
            read_start, read_end = bounds[idx]
            if read_end > start:
                candidate_indices.append((idx, read_start, read_end))
    else:
        for pos in range(end_cut, valid_count):
            idx = end_order[pos]
            read_start, read_end = bounds[idx]
            if read_start < end:
                candidate_indices.append((idx, read_start, read_end))

    for idx, read_start, read_end in sorted(candidate_indices):
        yield idx, all_reads[idx], read_start, read_end


def iter_broad_reads_overlapping_viewport(state, all_reads: list[dict], start: int, end: int):
    """Yield broad-cache reads whose cache-relative read span overlaps a viewport."""
    for _idx, read, _read_start, _read_end in iter_broad_read_overlaps(state, all_reads, start, end):
        yield read


def _clip_interval_to_viewport(interval, viewport_offset: int, region_width: int, *, call=None):
    """Project one absolute interval and keep only the visible span."""
    if len(interval) < 2:
        return None
    start = interval[0] - viewport_offset
    end = interval[1] - viewport_offset
    if start == end and call is not None:
        from services.lift.reads import keep_interval
        if keep_interval(interval, viewport_offset, region_width, call):
            return start, end, interval[2] if len(interval) > 2 else 0
    if end <= 0 or start >= region_width:
        return None
    clipped_start = max(0, start)
    clipped_end = min(region_width, end)
    if clipped_end <= clipped_start:
        return None
    size = interval[2] if len(interval) > 2 else interval[1] - interval[0]
    return clipped_start, clipped_end, size


def _get_interval_index(container: dict):
    intervals = container.get("intervals") or []
    cached = container.get("_fiberbrowser_interval_index")
    cache_key = (id(intervals), len(intervals))
    if cached and len(cached) == 5 and cached[0] == cache_key:
        return intervals, cached[1], cached[2], cached[3], cached[4]

    starts = []
    ends = []
    positive_prefix = [0]
    positive_count = 0
    for interval in intervals:
        if len(interval) >= 2:
            starts.append(interval[0])
            ends.append(interval[1])
        else:
            starts.append(0)
            ends.append(0)
        if len(interval) > 2 and interval[2] > 0:
            positive_count += 1
        positive_prefix.append(positive_count)

    ordered = all(starts[i - 1] <= starts[i] and ends[i - 1] <= ends[i] for i in range(1, len(starts)))
    index = (tuple(starts), tuple(ends), tuple(positive_prefix), ordered)
    container["_fiberbrowser_interval_index"] = (cache_key, *index)
    return intervals, index[0], index[1], index[2], index[3]


def _visible_interval_range(container: dict, view_start: int, view_end: int):
    intervals, starts, ends, positive_prefix, ordered = _get_interval_index(container)
    if not intervals:
        return intervals, range(0), positive_prefix
    if not ordered:
        # Legacy molecular-frame MSPs can arrive in reverse genomic order;
        # overlapping/nested annotations also need their original row order.
        return intervals, [i for i in range(len(intervals)) if ends[i] > view_start and starts[i] < view_end], positive_prefix
    lo = bisect_right(ends, view_start)
    hi = bisect_left(starts, view_end, lo)
    return intervals, range(lo, hi), positive_prefix


def _column_view(intervals, viewport_offset: int, region_width: int, calls=()):
    """For an ``IntColumn`` of ``[start, end, size]`` (read row format 2,
    services/read_columns.py): ``(kept indices, starts, ends, sizes)`` of the
    intervals the projection loops below keep, clipped, as arrays; None for
    any other value (the loops then run). Kept: a visible span, or a
    zero-width insertion marker with a call inside ``[0, width]``
    (``lift.reads.keep_interval``)."""
    if type(intervals) is not IntColumn or intervals.width is None or intervals.width < 3:
        return None
    import numpy as np
    arr = intervals.array
    rel_start = arr[:, 0] - viewport_offset
    rel_end = arr[:, 1] - viewport_offset
    clipped_start = np.maximum(rel_start, 0)
    clipped_end = np.minimum(rel_end, region_width)
    keep = clipped_end > clipped_start
    marker = ~keep & (rel_start == rel_end) & (rel_start >= 0) & (rel_start <= region_width)
    if marker.any():
        for i in np.flatnonzero(marker).tolist():
            marker[i] = i < len(calls) and calls[i] is not None
        keep |= marker
    kept = np.flatnonzero(keep)
    return kept, clipped_start[kept], clipped_end[kept], arr[kept, 2]


def _project_primary_intervals(read: dict, viewport_offset: int, region_width: int, *, index_intervals=True):
    column = _column_view(read.get("intervals"), viewport_offset, region_width,
                          ((read.get("live_lift") or {}).get("calls") or {}).get("intervals") or ())
    if column is not None:
        # The loop below on the column's array (same intervals, qualities and types).
        kept, starts, ends, sizes = column
        qualities = read.get("qualities")
        adjusted_intervals = tuple(zip(starts.tolist(), ends.tolist(), sizes.tolist()))
        if qualities is None:
            return adjusted_intervals, None
        import numpy as np
        positive = read["intervals"].array[:, 2] > 0
        index = np.cumsum(positive) - positive  # positive intervals before each
        take = kept[positive[kept]]
        return adjusted_intervals, [qualities[i] for i in index[take].tolist() if i < len(qualities)]
    adjusted_intervals = []
    adjusted_qualities = []
    qualities = read.get("qualities")
    view_start = viewport_offset
    view_end = viewport_offset + region_width
    calls = ((read.get("live_lift") or {}).get("calls") or {}).get("intervals") or ()
    if index_intervals and not calls:
        intervals, visible_range, positive_prefix = _visible_interval_range(read, view_start, view_end)
    else:
        intervals = read.get("intervals") or []
        visible_range, positive_prefix = range(len(intervals)), None
    positive_count = 0

    for idx in visible_range:
        interval = intervals[idx]
        if len(interval) < 2:
            continue
        is_positive = len(interval) > 2 and interval[2] > 0
        positive_index = positive_prefix[idx] if positive_prefix is not None else positive_count
        if is_positive:
            positive_count += 1
        rel_start = interval[0] - viewport_offset
        rel_end = interval[1] - viewport_offset
        clipped_start = 0 if rel_start < 0 else rel_start
        clipped_end = region_width if rel_end > region_width else rel_end
        if clipped_end <= clipped_start:
            from services.lift.reads import keep_interval
            if not keep_interval(interval, viewport_offset, region_width, calls[idx] if idx < len(calls) else None):
                continue
        size = interval[2] if len(interval) > 2 else interval[1] - interval[0]
        adjusted_intervals.append((clipped_start, clipped_end, size))
        if is_positive and qualities is not None and positive_index < len(qualities):
            adjusted_qualities.append(qualities[positive_index])

    return tuple(adjusted_intervals), adjusted_qualities if qualities is not None else None


def _project_positions(positions, viewport_offset: int, region_width: int) -> list[int]:
    if type(positions) is IntColumn and positions.width is None:
        rel = positions.array - viewport_offset
        return rel[(rel >= 0) & (rel < region_width)].tolist()
    adjusted = []
    for pos in positions or []:
        rel = pos - viewport_offset
        if 0 <= rel < region_width:  # half-open: the base at `end` is outside
            adjusted.append(rel)
    return adjusted


def _project_deam_events(events, viewport_offset: int, region_width: int) -> list[list[int]]:
    adjusted = []
    for event in events or []:
        if not event:
            continue
        rel = event[0] - viewport_offset
        if 0 <= rel < region_width:  # half-open: the base at `end` is outside
            adjusted.append([rel, event[1] if len(event) > 1 else 0])
    return adjusted


def _stacked_rows(starts, ends, sizes) -> list:
    """``[[start, end, size], ...]`` as Python ints: the rows ``zip`` of the three arrays' lists gives, in one pass."""
    import numpy as np
    return np.stack((starts, ends, sizes), axis=1).tolist() if len(starts) else []


def _whole_track(track, n: int) -> list:
    """A quality track for intervals ``0..n-1`` all kept: the values the per-index loop takes (0 past a short track).
    A list or ``IntColumn`` slices to a list of the same values; any other track takes the loop."""
    head = track[:n]
    if type(head) is not list:
        return [track[idx] if idx < len(track) else 0 for idx in range(n)]
    return head + [0] * (n - len(head)) if len(head) < n else head


def _project_layer_intervals(
    layer: dict,
    viewport_offset: int,
    region_width: int,
    *,
    include_qualities: bool = True,
    index_intervals: bool = True,
    calls=(),
) -> Optional[dict]:
    intervals = layer.get("intervals") or []
    adjusted_intervals = []
    kept_indices = []
    view_start = viewport_offset
    view_end = viewport_offset + region_width
    column = _column_view(intervals, viewport_offset, region_width, calls)
    if column is not None:
        kept, starts, ends, sizes = column
        adjusted_intervals = _stacked_rows(starts, ends, sizes)
        kept_indices = kept.tolist()
        visible_range = ()
    elif index_intervals and not calls:
        intervals, visible_range, _positive_prefix = _visible_interval_range(layer, view_start, view_end)
    else:
        visible_range = range(len(intervals))
    for idx in visible_range:
        interval = intervals[idx]
        if len(interval) < 2:
            continue
        rel_start = interval[0] - viewport_offset
        rel_end = interval[1] - viewport_offset
        clipped_start = 0 if rel_start < 0 else rel_start
        clipped_end = region_width if rel_end > region_width else rel_end
        if clipped_end <= clipped_start:
            from services.lift.reads import keep_interval
            if not keep_interval(interval, viewport_offset, region_width, calls[idx] if idx < len(calls) else None):
                continue
        size = interval[2] if len(interval) > 2 else interval[1] - interval[0]
        adjusted_intervals.append([clipped_start, clipped_end, size])
        kept_indices.append(idx)

    if not adjusted_intervals:
        return None

    adjusted_layer = {"intervals": adjusted_intervals}
    source_intervals = layer.get("source_intervals")
    if source_intervals is not None:
        adjusted_layer["source_intervals"] = [
            [
                int(source_intervals[idx][0]) - viewport_offset,
                int(source_intervals[idx][1]) - viewport_offset,
                (
                    int(source_intervals[idx][2])
                    if len(source_intervals[idx]) > 2
                    else int(source_intervals[idx][1]) - int(source_intervals[idx][0])
                ),
            ]
            if idx < len(source_intervals)
            else list(adjusted_intervals[position])
            for position, idx in enumerate(kept_indices)
        ]
    qualities = layer.get("qualities")
    if include_qualities and qualities is not None:
        every = len(kept_indices) == len(intervals) and (not kept_indices or kept_indices[-1] == len(kept_indices) - 1)
        adjusted_layer["qualities"] = [
            # Malformed short AQ tracks fail closed at the missing interval
            # instead of compressing later values onto the wrong calls.
            _whole_track(track, len(kept_indices)) if every else
            [track[idx] if idx < len(track) else 0 for idx in kept_indices]
            for track in qualities
        ]
    if include_qualities and layer.get("quality_names") is not None:
        adjusted_layer["quality_names"] = layer.get("quality_names")
    for meta_key in ("annotation_names", "circular_ids"):
        meta_values = layer.get(meta_key)
        if meta_values:
            projected_values = [
                str(meta_values[idx]) if idx < len(meta_values) else ""
                for idx in kept_indices
            ]
            if any(projected_values):
                adjusted_layer[meta_key] = projected_values
    # Regularity layer metadata: the lane's colour scale and digest and the patches' label key (lk) as they are, the
    # window grid's reach re-based.
    for meta_key in ("scale", "params_digest", "lk", "pg"):
        if meta_key in layer:
            adjusted_layer[meta_key] = layer[meta_key]
    reach = layer.get("reach")
    if isinstance(reach, (list, tuple)) and len(reach) == 2:
        adjusted_layer["reach"] = [int(reach[0]) - viewport_offset, int(reach[1]) - viewport_offset]
    if "quality_source" in layer:
        # A FIRE-scored MSP layer (services/fire_quality): 0 is a score there.
        adjusted_layer["quality_source"] = layer["quality_source"]
    return adjusted_layer


def _positive_primary_interval_payload(adjusted_intervals) -> list[list[int]]:
    return [
        [int(start), int(end), int(size)]
        for start, end, size in adjusted_intervals
        if size > 0
    ]


def project_broad_read_to_viewport(
    read: dict,
    *,
    viewport_offset: int,
    region_width: int,
    include_methylation: bool,
    layer_key: LayerKey,
    include_layer_qualities: bool = True,
    index_intervals: bool = True,
    bounds=False,
) -> tuple[Optional[dict], bool]:
    """Project a broad-cache read into viewport-relative compact coordinates.
    ``bounds``: this read's ``_read_viewport_bounds`` for the same view and layers, when the caller has them."""
    from services.background_work import checkpoint
    checkpoint()
    if bounds is False:
        bounds = _read_viewport_bounds(read, viewport_offset, region_width, layer_key)
    if bounds is None:
        return None, False
    _read_start, _read_end, is_spanning = bounds
    adjusted_intervals, adjusted_qualities = _project_primary_intervals(
        read, viewport_offset, region_width, index_intervals=index_intervals)

    adjusted_read = {"id": read["id"], "intervals": adjusted_intervals}
    # These identify the source alignment, not viewport-relative geometry.
    # Keep them unchanged so consensus overlays cannot cross-project between
    # same-QNAME records after a broad-cache read is cropped.
    for identity_key in (
        "library_id", "source_path", "record_sha256", "alignment_occurrence",
        "reference_start", "reference_end", "alignment_orientation",
        "chemical_strand", "daf_strand", "strand", "_original_id", "_display_id",
        "alignment_spans", "signal",
        # st/SEQ strand disagreement and graph-lift provenance (record-level).
        "strand_conflict", "lift", "analysis_id", "_fiberbrowser_inferred_strand", "lift_flipped", "strand_frame",
        # SV events are in absolute reference coordinates: never shifted.
        "sv",
        "aligned_blocks", "sv_segments", "sequence_span",
        "sv_alignments", "supplementary",
        # The molecule's scalars (nucmol / nfrmol: services/nuc/scalars.py), the same in every view, and the receipt
        # that its nucleosome groups are live outputs.
        "_fiberbrowser_scalars", "_fiberbrowser_nuc_without_calls", "nuc_live",
        # The dataset's regularity reference for the row's nucreg tiles (cluster fill, frac_above_ref).
        "_fiberbrowser_nucreg_ref",
        # A meta-locus row's provenance (site, real coordinates, shared flag) and its record's own read name.
        "meta", "source_id",
    ):
        if identity_key in read:
            adjusted_read[identity_key] = read[identity_key]
    if include_methylation and read.get("methyl"):
        adjusted_read["methyl"] = _project_positions(read["methyl"], viewport_offset, region_width)
    if include_methylation and read.get("methyl_m6a"):
        adjusted_read["methyl_m6a"] = _project_positions(read["methyl_m6a"], viewport_offset, region_width)
    if include_methylation and read.get("methyl_m5c"):
        adjusted_read["methyl_m5c"] = _project_positions(read["methyl_m5c"], viewport_offset, region_width)
    if include_methylation and read.get("deam"):
        adjusted_read["deam"] = _project_deam_events(read["deam"], viewport_offset, region_width)
    if include_methylation and read.get("possible_deam_ct"):
        adjusted_read["possible_deam_ct"] = _project_positions(
            read["possible_deam_ct"], viewport_offset, region_width
        )
    if include_methylation and read.get("possible_deam_ga"):
        adjusted_read["possible_deam_ga"] = _project_positions(
            read["possible_deam_ga"], viewport_offset, region_width
        )
    if adjusted_qualities:
        adjusted_read["qualities"] = adjusted_qualities
    if layer_key_includes(layer_key, "fire", "msp") and read.get("fire"):
        adjusted_fire = []
        calls = ((read.get("live_lift") or {}).get("calls") or {}).get("fire") or ()
        column = _column_view(read["fire"], viewport_offset, region_width, calls)
        if column is not None:
            _kept, starts, ends, sizes = column
            adjusted_fire = _stacked_rows(starts, ends, sizes)
        for i, iv in enumerate(read["fire"] if column is None else ()):
            clipped = _clip_interval_to_viewport(iv, viewport_offset, region_width,
                                                 call=calls[i] if i < len(calls) else None)
            if clipped is not None:
                adjusted_fire.append([clipped[0], clipped[1], clipped[2]])
        if adjusted_fire:
            adjusted_read["fire"] = adjusted_fire
            if read.get("fire_quality_source"):
                adjusted_read["fire_quality_source"] = read["fire_quality_source"]
    if layer_key_has_payload(layer_key) and read.get("layers"):
        adjusted_layers = {}
        derived_layers = []
        positive_primary_intervals = None
        for layer_name, layer in read["layers"].items():
            if not layer_key_includes(layer_key, layer_name):
                continue
            if layer_name == "nuc" and not read.get("live_lift") and not include_layer_qualities and nuc_layer_duplicates_primary(read):
                derived_layers.append("nuc")
                continue
            adjusted_layer = _project_layer_intervals(
                layer,
                viewport_offset,
                region_width,
                include_qualities=include_layer_qualities,
                index_intervals=index_intervals,
                calls=(((read.get("live_lift") or {}).get("calls") or {}).get(f"layer:{layer_name}") or ()),
            )
            if adjusted_layer is not None:
                if layer_name == "nuc" and not read.get("live_lift") and not include_layer_qualities:
                    if positive_primary_intervals is None:
                        positive_primary_intervals = _positive_primary_interval_payload(adjusted_intervals)
                    if adjusted_layer.get("intervals") == positive_primary_intervals:
                        derived_layers.append("nuc")
                        continue
                adjusted_layers[layer_name] = adjusted_layer
        if adjusted_layers:
            adjusted_read["layers"] = adjusted_layers
        if derived_layers:
            adjusted_read["derived_layers"] = derived_layers

    if not adjusted_intervals:
        # Explicit named layers can legitimately extend outside the visible
        # legacy ns/nl footprint envelope (for example a rescued tf_sr call at
        # an amplicon edge). Keep a neutral row spanning the visible explicit
        # annotations instead of dropping the read and its MA/AQ evidence.
        visible_annotations = list(adjusted_read.get("fire") or [])
        for layer in (adjusted_read.get("layers") or {}).values():
            visible_annotations.extend(layer.get("intervals") or [])
        # A live-lift row seen only through a body segment or a badge is still drawn.
        from services.lift.reads import _body_spans, _merge, clip_geometry, geometry_intervals
        geometry = clip_geometry(read.get("live_lift") or {}, viewport_offset, region_width)
        body = [[max(a, 0), min(b, region_width)] for a, b in _merge(_body_spans(geometry))
                if min(b, region_width) > max(a, 0)]
        visible_annotations.extend(body)
        visible_annotations.extend([b[0], b[0]] for b in geometry.get("badges") or ())
        if visible_annotations and body:
            # One neutral interval per body span: never one across a target gap between a lifted row's runs
            # (one record each on fiberhmm-lift) or a hole, where the row has no data.
            adjusted_read["intervals"] = [[a, b, 0] for a, b in body]
        elif visible_annotations:
            neutral_start = min(int(iv[0]) for iv in visible_annotations)
            neutral_end = max(int(iv[1]) for iv in visible_annotations)
            adjusted_read["intervals"] = [[neutral_start, neutral_end, 0]]
        elif not geometry_intervals({"live_lift": geometry}):
            return None, False

    if "live_lift" in read:
        # Crop parallel provenance only after FIRE, layers and the neutral
        # geometry exist, otherwise their call identities are silently lost.
        from services.lift.reads import crop_live_lift
        crop_live_lift(read, adjusted_read, viewport_offset, region_width)
    return adjusted_read, is_spanning


def _viewport_reads_from_broad(
    *,
    state,
    all_reads: list[dict],
    dataset,
    region_width: int,
    bc_start: int,
    start: int,
    end: int,
    spanning: bool,
    min_footprints: int,
    read_ids: Optional[list],
    include_methylation: bool,
    layer_key: LayerKey,
    include_layer_qualities: bool = True,
    quality_filters: Optional[Iterable[dict]] = None,
    bc_end: Optional[int] = None,
    row_filter: Optional[Callable] = None,
    cohort_out: Optional[dict] = None,
    overlay: Optional[Callable] = None,
) -> tuple[list[dict], int, int]:
    """``row_filter``: rows that never enter the working set (a lifted display's
    haplotype and display settings), applied before every count, filter and cap.
    ``overlay``: a function adding scan layers to a projected row (before quality filters)."""
    # Prepare the complete broad cohort before spatial, spanning or ID filters.
    from services.lift.capability import is_lifted
    if is_lifted(dataset):
        from services.lift.cohort import prepare_lift_cohort, cohort_scope
        purpose, hap, strand = cohort_scope(dataset)
        prepared = prepare_lift_cohort(all_reads, purpose, dataset.live_lift.settings, hap)
        all_reads = prepared.rows
        if cohort_out is not None:
            cohort_out.update(prepared.description)
        from services.read_strand import filter_reads_by_strand, strand_calls
        calls = strand_calls(state, dataset.id)
        # The session's cross-window cache, by molecule, as graph rows use it (reads.resolve_molecule_strands; graph
        # features review): an explicit call is the molecule's own; else a molecule called before keeps that call,
        # and one called from its marks here is cached. A molecule whose marks tie stays without a strand (never
        # re-inferred from one of its records alone).
        for r in all_reads:
            mol = (r.get("live_lift") or {}).get("molecule")
            if mol is None or (r.get("strand") in ("CT", "GA", ".") and not r.get("_fiberbrowser_inferred_strand")):
                if mol is not None and r.get("strand") in ("CT", "GA"):
                    calls[mol] = r["strand"]   # an explicit call is the molecule's in every window
                continue
            known = calls.get(mol)
            if known is not None:
                r["strand"], r["_fiberbrowser_inferred_strand"] = known, True
            elif r.get("strand") in ("CT", "GA"):
                calls[mol] = r["strand"]
            elif r.get("deam"):
                # (Its marks tie over the molecule: no strand, rather than one record's own majority.)
                r["strand"], r["_fiberbrowser_inferred_strand"] = ".", True
        if strand:
            all_reads = filter_reads_by_strand(all_reads, strand, calls)
        row_filter = None
    viewport_offset = start - bc_start
    viewport_reads = PackedReadBuilder() if bounded_analysis.get() else []
    total_overlapping = 0
    total_spanning = 0
    read_id_set = set(read_ids) if read_ids is not None and not isinstance(read_ids, set) else read_ids
    if read_id_set is not None and is_lifted(dataset):
        # A graph row's identity names its record's rows here (graph features).
        from services.read_selection import with_graph_record_keys
        read_id_set = with_graph_record_keys(read_id_set)
    quality_filters = list(
        active_quality_filters(state)
        if quality_filters is None
        else quality_filters
    )
    early_read_id_filter = read_id_set is not None and not quality_filters
    # A cold viewport load is already restricted to this exact region. The
    # projection below checks its geometry; building a second whole-cohort
    # spatial index here only repeats that work. Build the index lazily when
    # a later viewport actually needs a subset of the cached region.
    exact_view = bc_start == start and bc_end == end
    # Packed blocks release expanded rows after this pass. Per-row interval
    # indexes would be built once and thrown away without ever being reused.
    index_intervals = not exact_view and not isinstance(all_reads, PackedReads)
    candidates = all_reads if exact_view else iter_broad_reads_overlapping_viewport(
        state, all_reads, viewport_offset, viewport_offset + region_width,
    )
    from services.scoped_read_analysis import selected_analysis
    if selected_analysis.get() and read_id_set is not None:
        from services.packed_reads import select_read_ids
        candidates = select_read_ids(all_reads, read_id_set, aliases=True)
    for read in candidates:
        if row_filter is not None and not row_filter(read):
            continue
        if early_read_id_filter:
            bounds = _read_viewport_bounds(read, viewport_offset, region_width, layer_key)
            if bounds is None:
                continue
            _read_start, _read_end, is_spanning = bounds
            total_overlapping += 1
            if is_spanning:
                total_spanning += 1
            if spanning and not is_spanning:
                continue
            if not read_matches_id_filter(read, read_id_set):
                continue
            adjusted_read, _ = project_broad_read_to_viewport(
                read,
                viewport_offset=viewport_offset,
                region_width=region_width,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=include_layer_qualities,
                index_intervals=index_intervals,
                bounds=bounds,
            )
            if adjusted_read is not None and overlay is not None:
                adjusted_read = overlay(adjusted_read)
            if adjusted_read is not None and (not min_footprints or not adjusted_read.get("live_lift") or count_footprints(adjusted_read) >= min_footprints):
                viewport_reads.append(adjusted_read)
            continue

        adjusted_read, is_spanning = project_broad_read_to_viewport(
            read,
            viewport_offset=viewport_offset,
            region_width=region_width,
            include_methylation=include_methylation,
            layer_key=layer_key,
            include_layer_qualities=include_layer_qualities,
            index_intervals=index_intervals,
        )
        if adjusted_read is None:
            continue
        if overlay is not None:
            adjusted_read = overlay(adjusted_read)

        if quality_filters and quality_filters_apply_to(adjusted_read):
            if (
                quality_filters == list(getattr(state, "quality_filters", None) or [])
                and hasattr(state, "_apply_quality_filters")
            ):
                adjusted_read = state._apply_quality_filters(adjusted_read)
            else:
                adjusted_read = apply_quality_filters(adjusted_read, quality_filters)
            if adjusted_read is None:
                continue

        if min_footprints and adjusted_read.get("live_lift") and count_footprints(adjusted_read) < min_footprints:
            continue
        total_overlapping += 1
        if is_spanning:
            total_spanning += 1
        if spanning and not is_spanning:
            continue

        if read_ids is None or read_matches_id_filter(adjusted_read, read_id_set):
            viewport_reads.append(adjusted_read)

    if isinstance(viewport_reads, PackedReadBuilder):
        viewport_reads = viewport_reads.finish()

    return viewport_reads, total_overlapping, total_spanning


def _candidate_coverage_from_bounds(read_start: int, read_end: int, region_width: int) -> float:
    overlap_start = max(read_start, 0)
    overlap_end = min(read_end, region_width)
    if overlap_end <= overlap_start or region_width <= 0:
        return 0.0
    return (overlap_end - overlap_start) / region_width


def _coverage_sample_candidates(candidates: list[tuple[float, int, dict, bool]], max_reads: int):
    if max_reads <= 0:
        return candidates
    if len(candidates) <= max_reads:
        return candidates
    return heapq.nlargest(max_reads, candidates, key=lambda item: item[0])


def _with_pinned_candidates(selected, candidates):
    """The display selection plus the request's pinned reads (services/read_pins.py)."""
    from services.read_pins import compact_read_id, with_pinned
    return with_pinned(selected, candidates, lambda item: compact_read_id(item[2]))


def build_sampled_display_working_set(
    state,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    *,
    max_reads: int,
    spanning: bool = False,
    min_footprints: int = 0,
    hide_uncalled: Optional[bool] = None,
    include_methylation: bool = True,
    include_layers: bool = True,
    requested_layers: Optional[Iterable[str] | str] = None,
    include_layer_qualities: bool = True,
    build_bam_reads: Callable,
    build_bigbed_reads: Callable,
    load_bigbed_marks: Callable,
    infer_legacy_layers: Optional[bool] = None,
    legacy_nuc_min_size: Optional[int] = None,
    quality_filters: Optional[Iterable[dict]] = None,
    profile_max_reads: int = 0,
    profile_requested_layers: Optional[Iterable[str] | str] = None,
    profile_include_legacy_profiles: bool = False,
    timings: Optional[dict[str, float]] = None,
    sv_min_len: Optional[int] = None,
    sv_conflict_options=None,
    full_working_set: bool = False,
) -> tuple[WorkingSet, int]:
    """Build a display-sampled working set without projecting every candidate read.

    A deep BAM view keeps a stable sample of its reads (services/read_sampling.py),
    unless ``full_working_set``; the working set then carries ``sampling``
    (kept and total counts) for the panel to say so.

    ``sv_min_len``: also summarise the SV events of every candidate read (not
    only the sampled ones) as the working set's ``sv_summary``.

    The UI only receives a capped display pool, but the old path projected all
    overlapping reads with full layer payloads before sampling. This path keeps
    the same count semantics, samples by cheap read extents, then projects only
    the sampled reads.
    """
    if infer_legacy_layers is None:
        infer_legacy_layers = bool(getattr(state, "infer_legacy_layers", True))
    legacy_nuc_min_size = int(
        legacy_nuc_min_size
        if legacy_nuc_min_size is not None
        else getattr(state, "legacy_nuc_min_size", 90)
    )

    dataset = state.get_dataset(dataset_id)
    if not dataset:
        return WorkingSet([], 0, 0, chrom, start, end), 0
    from services.lift.reads import is_lifted
    if is_lifted(dataset):
        from services.lift.cohort import using_lift_cohort
        from services.read_metrics import sample_by_coverage, sample_stable_by_id
        with using_lift_cohort("display"):
            ws = build_working_set(state, dataset_id, chrom, start, end, spanning=spanning,
                min_footprints=min_footprints, include_methylation=include_methylation, include_layers=include_layers,
                requested_layers=requested_layers, include_layer_qualities=include_layer_qualities,
                quality_filters=quality_filters, infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size, build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads, load_bigbed_marks=load_bigbed_marks,
                stable_sampler=sample_stable_by_id)
        count = len(ws.reads)
        if max_reads and count > max_reads:
            from copy import copy
            ws = copy(ws)
            ws.reads = sample_by_coverage(ws.reads, max_reads, start, end)
        return ws, count
    effective_min_footprints = (
        int(min_footprints or 0)
        if dataset.available_layers.get("footprint", True)
        else 0
    )
    # Independent of Min footprints: its relaxation to 0 never shows uncalled reads.
    hide_uncalled = effective_hide_uncalled(dataset, hide_uncalled)

    layer_key = make_layer_key(include_layers, requested_layers)
    quality_filters = list(
        active_quality_filters(state)
        if quality_filters is None
        else quality_filters
    )
    if quality_filters:
        layer_key = layer_key_for_quality_filters(layer_key, quality_filters, expand_wildcard=False)
        include_layer_qualities = True
    include_methylation = bool(include_methylation)
    region_width = end - start
    now = time.time()

    chrom_size = circular_chrom_size(state, chrom)
    if chrom_size and circular_region_wraps(start, end, chrom_size):
        merged_inputs: list[dict] = []
        segment_sampling: list[dict] = []
        for segment in circular_view_segments(start, end, chrom_size):
            segment_set, _segment_working_count = build_sampled_display_working_set(
                state,
                dataset_id,
                chrom,
                segment.ref_start,
                segment.ref_end,
                max_reads=0,
                spanning=False,
                min_footprints=effective_min_footprints,
                hide_uncalled=hide_uncalled,
                include_methylation=include_methylation,
                include_layers=layer_key_has_payload(layer_key),
                requested_layers=None if layer_key is None else layer_key,
                include_layer_qualities=include_layer_qualities,
                build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads,
                load_bigbed_marks=load_bigbed_marks,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                quality_filters=[],
                full_working_set=full_working_set,
                profile_max_reads=0,
                profile_requested_layers=None,
                profile_include_legacy_profiles=profile_include_legacy_profiles,
                timings=None,
            )
            shift = segment.logical_start - start
            merged_inputs.extend(shift_compact_read(read, shift, segment.logical_start - segment.ref_start)
                for read in segment_set.reads)
            if getattr(segment_set, "sampling", None):
                segment_sampling.append(segment_set.sampling)

        viewport_reads = merge_compact_reads_by_id(merged_inputs)
        # The segments' scan overlays name the wrapped view before its quality filters run (the display
        # post-pass over this view is then a no-op and never restores a filtered mark).
        from services.scan.overlay import rewindow_receipts
        viewport_reads = rewindow_receipts(viewport_reads, chrom, start, end)
        if quality_filters:
            viewport_reads = [
                filtered
                for read in viewport_reads
                if (filtered := apply_quality_filters(read, quality_filters)) is not None
            ]
        total_overlapping = len(viewport_reads)
        total_spanning = sum(1 for read in viewport_reads if is_read_spanning(read, region_width))
        if spanning:
            viewport_reads = [
                read for read in viewport_reads
                if is_read_spanning(read, region_width)
            ]

        working_count = len(viewport_reads)
        candidates: list[tuple[float, int, dict, bool]] = []
        for idx, read in enumerate(viewport_reads):
            bounds = _read_viewport_bounds(read, 0, region_width)
            if bounds is None:
                continue
            read_start, read_end, is_spanning = bounds
            coverage = _candidate_coverage_from_bounds(read_start, read_end, region_width)
            candidates.append((coverage, idx, read, is_spanning))

        profile_metaprofile = None
        profile_read_count = 0
        profile_layers = normalize_requested_layers(profile_requested_layers)
        profile_candidates = None
        # Profile cap 0 means every eligible read, not no profile.
        if profile_layers:
            profile_candidates = _coverage_sample_candidates(candidates, int(profile_max_reads or 0))
            profile_reads = [read for _coverage, _idx, read, _is_spanning in profile_candidates]
            profile_read_count = len(profile_reads)
            profile_metaprofile = compute_compact_metaprofile_payload(
                profile_reads,
                region_width,
                list(profile_layers),
                include_legacy_profiles=profile_include_legacy_profiles,
                coordinate_offset=0,
            )

        max_reads_int = int(max_reads or 0)
        if profile_candidates is not None and max_reads_int > 0 and len(profile_candidates) >= max_reads_int:
            selected = _coverage_sample_candidates(profile_candidates, max_reads_int)
        else:
            selected = _coverage_sample_candidates(candidates, max_reads_int)
        selected = _with_pinned_candidates(selected, candidates)
        display_reads = [read for _coverage, _idx, read, _is_spanning in selected]

        circular_set = WorkingSet(
            display_reads,
            total_overlapping,
            total_spanning,
            chrom,
            start,
            end,
            profile_metaprofile=profile_metaprofile,
            profile_read_count=profile_read_count,
        )
        from services.read_sampling import merge_sampling_info
        circular_set.sampling = merge_sampling_info(segment_sampling)
        return circular_set, working_count

    broad_multiplier = configured_prefetch_multiplier(state)
    from services.read_stream import is_prefetch
    if full_working_set and not is_prefetch() and getattr(state, 'performance', {}).get('effective') != 'low':
        # An explicit full-cohort load must leave room for immediate navigation.
        # Keep one viewport on either side, as before visible-first sampling.
        broad_multiplier = max(3, broad_multiplier)
    if getattr(dataset, "data_type", None) == "bigbed" and not effective_min_footprints:
        # Companion files multiply the cost of decoding a widened window.
        # Keep nearby pans cached without making first paint wait for 10 views.
        broad_multiplier = min(broad_multiplier, 2)
    broad_width = region_width * broad_multiplier
    broad_start = max(0, start - (broad_width - region_width) // 2)
    broad_end = broad_start + broad_width

    # A deep view: a stable sample of its reads, unless every read was asked for.
    from services.read_sampling import sample_level as _display_sample_level
    low_memory = getattr(state, 'performance', {}).get('effective') == 'low'
    level = 0 if full_working_set and not low_memory else _display_sample_level(state, dataset, chrom, start, end)
    if level:
        # A read gone to by name must be shown: outside the sample, load every read.
        from services.read_pins import current_pins
        from services.read_sampling import keeps
        # A pin may name a segment ("name_1"): its record's name is either form.
        if not low_memory and any(not (keeps(pin, level) and keeps(re.sub(r"_\d+$", "", pin), level)) for pin in current_pins()):
            level = 0
    # A deep BAM: no more prefetch around the view than its reads afford.
    from services.read_sampling import bounded_prefetch
    if getattr(dataset, "data_type", None) == "bam":
        bounded = bounded_prefetch(state, dataset, chrom, start, end, broad_multiplier, level)
        if bounded != broad_multiplier:
            broad_multiplier = bounded
            broad_width = region_width * broad_multiplier
            broad_start = max(0, start - (broad_width - region_width) // 2)
            broad_end = broad_start + broad_width
    from services.compact_read_loader import short_terminal_footprint_bp_for
    load_token = read_load_token(state, chrom, short_terminal_footprint_bp_for(state), sample_level=level) if level else None

    phase_t0 = time.perf_counter()
    all_reads, broad_cache_key = find_broad_cache_entry(
        state,
        dataset_id,
        chrom,
        start,
        end,
        include_methylation,
        layer_key,
        now,
        include_layer_qualities=include_layer_qualities,
        infer_legacy_layers=infer_legacy_layers,
        legacy_nuc_min_size=legacy_nuc_min_size,
        min_footprints=effective_min_footprints,
        load_token=load_token,
        hide_uncalled=hide_uncalled,
    )

    if all_reads is None:
        all_reads, broad_cache_key = _load_and_cache_broad_reads_singleflight(
            state,
            dataset=dataset,
            dataset_id=dataset_id,
            chrom=chrom,
            viewport_start=start,
            viewport_end=end,
            broad_start=broad_start,
            broad_end=broad_end,
            broad_width=broad_width,
            include_methylation=include_methylation,
            layer_key=layer_key,
            include_layer_qualities=include_layer_qualities,
            build_bam_reads=build_bam_reads,
            build_bigbed_reads=build_bigbed_reads,
            load_bigbed_marks=load_bigbed_marks,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=effective_min_footprints,
            sample_level=level,
            hide_uncalled=hide_uncalled,
        )
    if timings is not None:
        timings['display_load_ms'] = (time.perf_counter() - phase_t0) * 1000

    bc_start = broad_cache_key[2] if broad_cache_key else broad_start
    viewport_offset = start - bc_start
    total_overlapping = 0
    total_spanning = 0
    working_count = 0
    candidates: list[tuple[float, int, dict, bool]] = []

    phase_t0 = time.perf_counter()
    display_index = getattr(all_reads, '_display_index', None)
    overlapping = (display_index.overlapping(viewport_offset, viewport_offset + region_width,
                                             include=geometry_filter(layer_key))
                   if display_index is not None else
                   iter_broad_read_overlaps(state, all_reads, viewport_offset, viewport_offset + region_width))
    for idx, read, abs_read_start, abs_read_end in overlapping:
        if display_index is not None:
            lo, hi = abs_read_start - viewport_offset, abs_read_end - viewport_offset
            bounds = (lo, hi, lo <= 0 and hi >= region_width)
        else:
            bounds = _read_viewport_bounds(read, viewport_offset, region_width, layer_key)
        if bounds is None:
            continue
        read_start, read_end, is_spanning = bounds
        total_overlapping += 1
        if is_spanning:
            total_spanning += 1
        if spanning and not is_spanning:
            continue
        working_count += 1
        coverage = _candidate_coverage_from_bounds(read_start, read_end, region_width)
        candidates.append((coverage, idx, read, is_spanning))
    if timings is not None:
        timings["display_candidate_ms"] = (time.perf_counter() - phase_t0) * 1000
    sv_summary = None
    if sv_min_len is not None:
        from services.sv_events import sv_summary_for_reads
        phase_t0 = time.perf_counter()
        sv_summary = sv_summary_for_reads(
            [read for _coverage, _idx, read, _is_spanning in candidates],
            start, end, int(sv_min_len), chrom=chrom, conflict_options=sv_conflict_options)
        if timings is not None:
            timings["sv_summary_ms"] = (time.perf_counter() - phase_t0) * 1000

    profile_metaprofile = None
    profile_read_count = 0
    profile_layers = normalize_requested_layers(profile_requested_layers)
    profile_candidates = None
    # Select by lightweight geometry before expanding any packed annotation
    # blocks. Hydrate the union of profile/display rows in source order once.
    phase_t0 = time.perf_counter()
    if profile_layers:
        profile_candidates = _coverage_sample_candidates(candidates, int(profile_max_reads or 0))
    if timings is not None:
        timings['display_profile_select_ms'] = (time.perf_counter() - phase_t0) * 1000
    phase_t0 = time.perf_counter()
    max_reads_int = int(max_reads or 0)
    if profile_candidates is not None and max_reads_int > 0 and len(profile_candidates) >= max_reads_int:
        selected = _coverage_sample_candidates(profile_candidates, max_reads_int)
    else:
        selected = _coverage_sample_candidates(candidates, max_reads_int)
    selected = _with_pinned_candidates(selected, candidates)
    if timings is not None:
        timings['display_select_ms'] = (time.perf_counter() - phase_t0) * 1000
    if display_index is not None:
        phase_t0 = time.perf_counter()
        hydrated = all_reads.take(item[1] for item in selected + (profile_candidates or []))
        selected = [(coverage, idx, hydrated[idx], spans) for coverage, idx, _, spans in selected]
        if profile_candidates is not None:
            profile_candidates = [(coverage, idx, hydrated[idx], spans)
                                  for coverage, idx, _, spans in profile_candidates]
        if timings is not None:
            timings['display_expand_ms'] = (time.perf_counter() - phase_t0) * 1000
    # Profile cap 0 means every eligible read, not no profile.
    if profile_layers:
        phase_t0 = time.perf_counter()
        profile_reads = [read for _coverage, _idx, read, _is_spanning in profile_candidates]
        if quality_filters:
            # The profile counts the calls the display shows: the same quality
            # gates (on copies; the broad cache keeps the raw reads).
            profile_reads = [
                filtered for read in profile_reads
                if (filtered := apply_quality_filters(read, quality_filters)) is not None
            ]
        profile_read_count = len(profile_reads)
        profile_metaprofile = compute_compact_metaprofile_payload(
            profile_reads,
            region_width,
            list(profile_layers),
            include_legacy_profiles=profile_include_legacy_profiles,
            coordinate_offset=viewport_offset,
        )
        if timings is not None:
            timings["display_profile_payload_ms"] = (time.perf_counter() - phase_t0) * 1000
            timings["display_profile_ms"] = (
                timings.get("display_profile_select_ms", 0.0)
                + timings.get("display_profile_payload_ms", 0.0)
            )

    # Tables-mode scans' layers go on the projected rows before the quality filters, as in
    # _viewport_reads_from_broad, so the display post-pass over this window finds their receipt and never restores
    # a filtered mark. (The profile rows above are broad-cache rows, in the cache's frame: left without them.)
    scan_overlay = None
    if state.__dict__.get('scan_registry'):
        from services.scan.overlay import prepare_scan_overlay
        scan_overlay = prepare_scan_overlay(state, dataset_id, chrom, start, end)
    viewport_reads = []
    phase_t0 = time.perf_counter()
    for _coverage, _idx, read, is_spanning in selected:
        adjusted_read, _ = project_broad_read_to_viewport(
            read,
            viewport_offset=viewport_offset,
            region_width=region_width,
            include_methylation=include_methylation,
            layer_key=layer_key,
            include_layer_qualities=include_layer_qualities,
            index_intervals=display_index is None,
        )
        if adjusted_read is None:
            continue
        if scan_overlay is not None:
            adjusted_read = scan_overlay(adjusted_read)
        if quality_filters:
            adjusted_read = apply_quality_filters(adjusted_read, quality_filters)
            if adjusted_read is None:
                continue
        viewport_reads.append(adjusted_read)
    if timings is not None:
        timings["display_project_ms"] = (time.perf_counter() - phase_t0) * 1000

    working_set = WorkingSet(
        viewport_reads,
        total_overlapping,
        total_spanning,
        chrom,
        start,
        end,
        profile_metaprofile=profile_metaprofile,
        profile_read_count=profile_read_count,
    )
    if sv_min_len is not None:
        working_set.sv_summary = sv_summary
    from services.read_sampling import sampling_info
    working_set.sampling = sampling_info(all_reads, start, end, total_overlapping, total_spanning)
    return working_set, working_count


class WorkingSetNotCached(Exception):
    """Raised under ``working_set_probe`` when building the working set would read the BAM."""


# Set while asking whether a view's working set can be built from the caches
# alone (services/first_paint.py): a build that would load reads raises
# ``WorkingSetNotCached`` instead.
working_set_probe: ContextVar[bool] = ContextVar("working_set_probe", default=False)
# Set while the read display builds a working set (named reads): a wildcard quality filter applies to the layers the
# view asked for and loads no others (layer_key_for_quality_filters expand_wildcard=False).
display_layers_only: ContextVar[bool] = ContextVar("display_layers_only", default=False)


def _build_working_set(
    state,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    *,
    spanning: bool = False,
    min_footprints: int = 0,
    hide_uncalled: Optional[bool] = None,
    read_ids: Optional[list] = None,
    include_methylation: bool = True,
    include_layers: bool = True,
    requested_layers: Optional[Iterable[str] | str] = None,
    include_layer_qualities: bool = True,
    quality_filters: Optional[Iterable[dict]] = None,
    build_bam_reads: Callable,
    build_bigbed_reads: Callable,
    load_bigbed_marks: Callable,
    stable_sampler: Callable,
    sample_seed: str = DEFAULT_SAMPLE_SEED,
    infer_legacy_layers: Optional[bool] = None,
    legacy_nuc_min_size: Optional[int] = None,
    broad_prefetch_multiplier: Optional[int] = None,
    force_reload: bool = False,
) -> WorkingSet:
    """Build a viewport working set from broad read caches.

    ``broad_prefetch_multiplier`` defaults to the server's ``--prefetch``.
    ``hide_uncalled``: leave out BAM reads without footprint calls
    (bam_tags.read_has_footprint_calls), whatever ``min_footprints`` is.
    """
    t0 = time.time()
    ensure_broad_cache_schema(state)
    sample_seed = normalize_sample_seed(sample_seed)
    if infer_legacy_layers is None:
        infer_legacy_layers = bool(getattr(state, "infer_legacy_layers", True))
    legacy_nuc_min_size = int(
        legacy_nuc_min_size
        if legacy_nuc_min_size is not None
        else getattr(state, "legacy_nuc_min_size", 90)
    )

    # The source's generation before the dataset is looked up: a dataset removed and re-added under this id
    # meanwhile moves it, and the rows loaded here are then cached under neither tier (3.1.5 audit).
    generation = dataset_generation(state, dataset_id)
    dataset = state.get_dataset(dataset_id)
    if not dataset:
        return WorkingSet([], 0, 0, chrom, start, end)
    effective_min_footprints = (
        int(min_footprints or 0)
        if dataset.available_layers.get("footprint", True)
        else 0
    )
    # Independent of Min footprints: its relaxation to 0 never shows uncalled reads.
    hide_uncalled = effective_hide_uncalled(dataset, hide_uncalled)

    chrom_size = circular_chrom_size(state, chrom)
    if chrom_size and circular_region_wraps(start, end, chrom_size):
        region_width = end - start
        merged_inputs: list[dict] = []
        for segment in circular_view_segments(start, end, chrom_size):
            segment_set = build_working_set(
                state,
                dataset_id,
                chrom,
                segment.ref_start,
                segment.ref_end,
                spanning=False,
                min_footprints=effective_min_footprints,
                hide_uncalled=hide_uncalled,
                read_ids=read_ids,
                include_methylation=include_methylation,
                include_layers=include_layers,
                requested_layers=requested_layers,
                include_layer_qualities=include_layer_qualities,
                quality_filters=quality_filters,
                build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads,
                load_bigbed_marks=load_bigbed_marks,
                stable_sampler=stable_sampler,
                sample_seed=sample_seed,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                broad_prefetch_multiplier=broad_prefetch_multiplier,
                force_reload=force_reload,
            )
            shift = segment.logical_start - start
            merged_inputs.extend(shift_compact_read(read, shift, segment.logical_start - segment.ref_start)
                for read in segment_set.reads)

        viewport_reads = merge_compact_reads_by_id(merged_inputs)
        # Each segment overlaid its rows before its quality filters: their receipts name this view, so the
        # post-pass over it (BrowserState.build_working_set) never restores a filtered mark.
        from services.scan.overlay import rewindow_receipts
        viewport_reads = rewindow_receipts(viewport_reads, chrom, start, end)
        total_overlapping = len(viewport_reads)
        total_spanning = sum(1 for read in viewport_reads if is_read_spanning(read, region_width))
        if spanning:
            viewport_reads = [
                read for read in viewport_reads
                if is_read_spanning(read, region_width)
            ]

        if (
            (read_ids is None or getattr(state, 'performance', {}).get('effective') == 'low')
            and state.max_working_reads
            and state.max_working_reads > 0
            and len(viewport_reads) > state.max_working_reads
        ):
            viewport_reads = stable_sampler(
                viewport_reads,
                state.max_working_reads,
                seed=f"{sample_seed}:working_set:{dataset_id}:{chrom}:circular",
            )

        t1 = time.time()
        if t1 - t0 > 0.01:
            log_working_set_diagnostic(
                f"  Circular working set: {dataset_id} {len(viewport_reads)} reads "
                f"({total_spanning} spanning) in {t1-t0:.3f}s"
            )
        return WorkingSet(viewport_reads, total_overlapping, total_spanning, chrom, start, end)

    layer_key = make_layer_key(include_layers, requested_layers)
    quality_filters = list(
        active_quality_filters(state)
        if quality_filters is None
        else quality_filters
    )
    if quality_filters:
        layer_key = layer_key_for_quality_filters(layer_key, quality_filters, expand_wildcard=not display_layers_only.get())
        include_layer_qualities = True
    include_layers = layer_key_has_payload(layer_key)
    region_width = end - start
    now = time.time()
    cacheable = read_ids is None
    epoch = layer_epoch(state, dataset_id, layer_key)
    from services.compact_read_loader import short_terminal_footprint_bp_for
    terminal_bp = short_terminal_footprint_bp_for(state)
    from services.read_sampling import sample_level, sampling_info
    low_memory = getattr(state, 'performance', {}).get('effective') == 'low'
    from services.read_sampling import decode_read_scope
    from services.lift.reads import display_sampling
    level = (1 if decode_read_scope.get() is not None else sample_level(state, dataset, chrom, start, end)) if low_memory or display_sampling(dataset) else 0
    from services.cluster_sample import cluster_sample_scope
    cluster_sample = cluster_sample_scope.get()
    if cluster_sample is not None:
        level = 1
    topology = read_load_token(state, chrom, terminal_bp, sample_level=level)
    from services.lift.reads import display_row_filter
    from services.lift.cohort import cohort_key
    lift_display = cohort_key(dataset)

    # Tables-mode scans bound to the dataset put their layers and scalars on the rows before quality filters and
    # metaprofiles see them (feature hub agy A5); the scans are part of the cached working set's identity.
    scan_overlay, overlay_key = None, ()
    if state.__dict__.get('scan_registry'):
        from services.scan.overlay import overlay_signature, prepare_scan_overlay
        overlay_key = overlay_signature(state, dataset_id)
    working_cache_key = make_working_cache_key(
        dataset_id,
        chrom,
        start,
        end,
        spanning,
        effective_min_footprints,
        state.max_working_reads,
        include_methylation,
        layer_key,
        quality_filters,
        sample_seed,
        infer_legacy_layers,
        legacy_nuc_min_size,
        include_layer_qualities,
        # A lifted display's haplotype rule: its rows are filtered before the cap below.
        topology=topology if lift_display is None else (*topology, lift_display),
        hide_uncalled=hide_uncalled,
    ) + ((('scan-overlay', overlay_key),) if overlay_key else ())
    # Named reads (a sort or analysis of selected reads: under cluster refill, the focused clusters' members): kept
    # under the same key plus their ids, so a repeat neither decodes them again nor filters the broad cohort for them
    # again (3.1.5). Every invalidation of the unscoped entries (dataset, layers, filters, clear_cache) drops these.
    scoped_key = None
    if read_ids is not None and _scoped_cacheable(state, dataset, read_ids, low_memory, cluster_sample):
        from services.scoped_read_analysis import selected_analysis
        from services.nuc.store import nuc_identity
        # (A selected analysis counts its totals over its own reads: its entries are its own.)
        from services.cluster_sample import assigned_cluster_scope
        scoped_key = working_cache_key + (('scoped-read-ids', _read_ids_digest(read_ids), bool(selected_analysis.get()),
                                           bool(assigned_cluster_scope.get()), nuc_identity(dataset)),)
    lookup_key = working_cache_key if cacheable else scoped_key
    if not force_reload and lookup_key is not None:
        cache_lock, _inflight = _broad_cache_sync(state)
        with cache_lock:
            cached = state._working_set_cache.get(lookup_key)
            if cached:
                working_set, timestamp = cached
                timeout = state._working_set_cache_timeout
                if timeout is None or now - timestamp <= timeout:
                    state._working_set_cache.move_to_end(lookup_key)
                    return working_set if cacheable else _own_reads(working_set)
                state._working_set_cache.pop(lookup_key, None)

    if broad_prefetch_multiplier is None:
        broad_prefetch_multiplier = configured_prefetch_multiplier(state)
    broad_multiplier = max(1, int(broad_prefetch_multiplier or 1))
    if level:
        from services.read_sampling import bounded_prefetch
        broad_multiplier = bounded_prefetch(state, dataset, chrom, start, end, broad_multiplier, level)
    if getattr(dataset, "data_type", None) == "bigbed" and not effective_min_footprints:
        broad_multiplier = min(broad_multiplier, 2)
    broad_width = region_width * broad_multiplier
    broad_start = max(0, start - (broad_width - region_width) // 2)
    broad_end = broad_start + broad_width
    chrom_len = state._chrom_size_for(chrom) if hasattr(state, "_chrom_size_for") else None
    if chrom_len:
        if broad_end > chrom_len:
            broad_end = int(chrom_len)
            broad_start = max(0, min(broad_start, broad_end - broad_width))
        if broad_start > start:
            broad_start = max(0, start)

    served_sampled = False
    if force_reload:
        all_reads, broad_cache_key = None, None
    else:
        all_reads, broad_cache_key = find_broad_cache_entry(
            state,
            dataset_id,
            chrom,
            start,
            end,
            include_methylation,
            layer_key,
            now,
            include_layer_qualities=include_layer_qualities,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=effective_min_footprints,
            load_token=topology,
            hide_uncalled=hide_uncalled,
        )
        if all_reads is None and read_ids is not None:
            all_reads, broad_cache_key = _sampled_entry_with_reads(
                state, dataset, dataset_id, chrom, start, end, read_ids, include_methylation, layer_key, now,
                include_layer_qualities=include_layer_qualities, infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size, min_footprints=effective_min_footprints,
                terminal_bp=terminal_bp, hide_uncalled=hide_uncalled,
            )
            served_sampled = all_reads is not None

    from services.scoped_read_analysis import selected_analysis
    if all_reads is None and selected_analysis.get() and read_ids is not None and not force_reload:
        if not read_ids:
            return WorkingSet([], 0, 0, chrom, start, end)
        from services.lift.cohort import raw_qnames
        raw_ids = raw_qnames(read_ids, dataset) if dataset.data_type == "bam_livelift" else set(map(str, read_ids))
        # (Kept under the scoped key: looked up above; 3.1.5.)
        scope = decode_read_scope.set(dict(only_ids=raw_ids,
            raw_aliases={re.sub(r'_\d+$', '', str(name)) for name in raw_ids}))
        try:
            scoped_set = _build_working_set(state, dataset_id, chrom, start, end,
                spanning=spanning, min_footprints=min_footprints, hide_uncalled=hide_uncalled, read_ids=read_ids,
                include_methylation=include_methylation, include_layers=include_layers,
                requested_layers=requested_layers, include_layer_qualities=include_layer_qualities,
                quality_filters=quality_filters, build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads, load_bigbed_marks=load_bigbed_marks,
                stable_sampler=stable_sampler, sample_seed=sample_seed,
                infer_legacy_layers=infer_legacy_layers, legacy_nuc_min_size=legacy_nuc_min_size,
                broad_prefetch_multiplier=1, force_reload=True)
        finally:
            decode_read_scope.reset(scope)
        if scoped_key is not None and scoped_set.reads:
            _store_working_set(state, scoped_key, _own_reads(scoped_set), dataset_id, generation, layer_key, epoch,
                               pack=False)
        return scoped_set
    if all_reads is None:
        if working_set_probe.get():
            # Asked only whether the view is cached (services/first_paint.py): it is not.
            raise WorkingSetNotCached()
        if force_reload:
            all_reads = _load_broad_reads(
                dataset=dataset,
                dataset_id=dataset_id,
                chrom=chrom,
                broad_start=broad_start,
                broad_end=broad_end,
                broad_width=broad_width,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=include_layer_qualities,
                build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads,
                load_bigbed_marks=load_bigbed_marks,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                min_footprints=effective_min_footprints,
                short_terminal_footprint_bp=terminal_bp,
                sample_level=level,
                hide_uncalled=hide_uncalled,
            )
            broad_cache_key = (
                dataset_id, chrom, broad_start, broad_end,
                bool(include_methylation), layer_key,
                bool(include_layer_qualities), bool(infer_legacy_layers),
                int(legacy_nuc_min_size or 90), effective_min_footprints,
                topology, bool(hide_uncalled),
            )
            _store_broad_cache_entry(state, broad_cache_key, all_reads, generation, epoch)
        else:
            all_reads, broad_cache_key = _load_and_cache_broad_reads_singleflight(
                state,
                dataset=dataset,
                dataset_id=dataset_id,
                chrom=chrom,
                viewport_start=start,
                viewport_end=end,
                broad_start=broad_start,
                broad_end=broad_end,
                broad_width=broad_width,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=include_layer_qualities,
                build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads,
                load_bigbed_marks=load_bigbed_marks,
                infer_legacy_layers=infer_legacy_layers,
                legacy_nuc_min_size=legacy_nuc_min_size,
                min_footprints=effective_min_footprints,
                short_terminal_footprint_bp=terminal_bp,
                sample_level=level,
                hide_uncalled=hide_uncalled,
            )

    bc_start = broad_cache_key[2] if broad_cache_key else broad_start
    # A cached working set already contains the overlay (and its quality
    # filters). Fetch scan tables only when rows actually need projecting.
    if overlay_key:
        scan_overlay = prepare_scan_overlay(state, dataset_id, chrom, start, end)
    cohort_description = {}
    viewport_reads, total_overlapping, total_spanning = _viewport_reads_from_broad(
        state=state,
        all_reads=all_reads,
        dataset=dataset,
        region_width=region_width,
        bc_start=bc_start,
        start=start,
        end=end,
        spanning=spanning,
        min_footprints=effective_min_footprints,
        read_ids=read_ids,
        include_methylation=include_methylation,
        layer_key=layer_key,
        include_layer_qualities=include_layer_qualities,
        quality_filters=quality_filters,
        bc_end=broad_cache_key[3] if broad_cache_key else broad_end,
        row_filter=display_row_filter(dataset),
        cohort_out=cohort_description,
        overlay=scan_overlay,
    )
    sampling_metadata = sampling_info(all_reads, start, end, total_overlapping, total_spanning) if level else None
    if sampling_metadata:
        from services.lift.reads import is_lifted, scoped_sampling_info
        if is_lifted(dataset):
            sampling_metadata = scoped_sampling_info(sampling_metadata)
        if decode_read_scope.get() is not None or cluster_sample is not None:
            sampling_metadata['fraction'] = sampling_metadata['kept'] / max(1, sampling_metadata['total'])
        total_overlapping = sampling_metadata['total']
        total_spanning = sampling_metadata['total_spanning']
    if served_sampled and all_reads is not None:
        # Served from the display's sampled load: the view's totals, not the
        # sample's. The sample knows every alignment in view exactly; the share
        # its own reads keep under this analysis' filters scales that (exact
        # when no read is filtered).
        from services.read_sampling import sampling_info
        info = sampling_info(all_reads, start, end, total_overlapping, total_spanning)
        if info and info["kept"] > 0:
            total_overlapping = round(info["total"] * total_overlapping / info["kept"])
        if info and info["kept_spanning"] > 0:
            total_spanning = round(info["total_spanning"] * total_spanning / info["kept_spanning"])

    if (
        (read_ids is None or low_memory)
        and state.max_working_reads
        and state.max_working_reads > 0
        and len(viewport_reads) > state.max_working_reads
    ):
        viewport_reads = stable_sampler(
            viewport_reads,
            state.max_working_reads,
            seed=f"{sample_seed}:working_set:{dataset_id}:{chrom}",
        )

    t1 = time.time()
    if t1 - t0 > 0.01:
        log_working_set_diagnostic(f"  Working set: {dataset_id} {len(viewport_reads)} reads ({total_spanning} spanning) in {t1-t0:.3f}s")

    working_set = WorkingSet(viewport_reads, total_overlapping, total_spanning, chrom, start, end)
    working_set.sampling = sampling_metadata
    if cohort_description:
        working_set.lift_cohort = {**cohort_description, "scope": "broad load before viewport filters",
                                   "overlapping_rows": total_overlapping, "used_rows": len(viewport_reads)}
    if cacheable:
        _store_working_set(state, working_cache_key, working_set, dataset_id, generation, layer_key, epoch, t1)
    elif scoped_key is not None and not force_reload and not served_sampled and viewport_reads:
        # (Only a whole-cohort answer: never one served from a sampled load, nor an empty one.)
        _store_working_set(state, scoped_key, _own_reads(working_set), dataset_id, generation, layer_key, epoch, t1,
                           pack=False)

    return working_set


def _scoped_cacheable(state, dataset, read_ids, low_memory: bool, cluster_sample) -> bool:
    """Whether a named-read working set may be kept (3.1.5): an ordinary load of an ordinary dataset. Not in Low
    memory, nor under a cluster sample (sampled cohorts), nor for a lifted dataset (its rows' strands follow the
    session's cross-window calls), nor for one with qualified molecule rows (multi-library native ids), nor inside an
    outer decode scope."""
    from services.read_sampling import decode_read_scope
    from services.lift.reads import is_lifted
    if low_memory or cluster_sample is not None or decode_read_scope.get() is not None:
        return False
    if getattr(dataset, "data_type", None) == "bam_livelift" or is_lifted(dataset) or getattr(dataset, "molecule_groups", None):
        return False
    return True


def _own_reads(working_set: WorkingSet) -> WorkingSet:
    """The working set with its own list of reads and its own derived caches (a scoped entry is shared between the
    requests it serves; before 3.1.5 each got a new one)."""
    if not isinstance(working_set.reads, list):
        return working_set
    import copy
    from services.byte_cache import shared_cache
    out = copy.copy(working_set)
    out.reads = list(working_set.reads)
    out._read_by_id = None
    out._interval_table_cache = shared_cache()
    return out


def _read_ids_digest(read_ids) -> str:
    """An order-free digest of a set of read ids (a scoped working set's part of its cache key); each id is length-
    prefixed, so no two sets share one."""
    import hashlib
    h = hashlib.blake2b(digest_size=16)
    for name in sorted({str(r) for r in read_ids}):
        raw = name.encode('utf-8', 'surrogatepass')
        h.update(len(raw).to_bytes(8, 'little'))
        h.update(raw)
    return h.hexdigest()


def _store_working_set(state, key: tuple, working_set: WorkingSet, dataset_id: str, generation, layer_key, epoch,
                       stamp: Optional[float] = None, pack: bool = True) -> None:
    """Keep a built working set under ``key``, unless its source or layers changed while it was built. ``pack``:
    large sets are kept compressed (expanded again on every use); a scoped set (a repeated sort of named reads) is
    kept as objects, its bytes still counted against the cache's budget."""
    viewport_reads = working_set.reads
    if pack and isinstance(state._working_set_cache, ByteCache) and len(viewport_reads) >= 4096:
        import copy
        retained = copy.copy(working_set)
        # Packing yields to navigation. Never pause while holding the
        # cache lock the new visible request needs to look up its reads.
        # This exact-viewport cache serves analyses by sequential iteration.
        # The broad cohort owns the spatial index used for navigation.
        retained.reads = pack_reads(viewport_reads, display_index=False)
    else:
        retained = working_set
    cache_lock, _inflight = _broad_cache_sync(state)
    with cache_lock:
        if dataset_generation(state, dataset_id) == generation and layer_epoch(state, dataset_id, layer_key) == epoch:
            state._working_set_cache[key] = (retained, time.time() if stamp is None else stamp)
            state._working_set_cache.move_to_end(key)
            while not isinstance(state._working_set_cache, ByteCache) and len(state._working_set_cache) > state._working_set_cache_max:
                state._working_set_cache.popitem(last=False)


from functools import wraps


@wraps(_build_working_set)
def build_working_set(state, dataset_id, chrom, start, end, **kwargs):
    """Cap explicit analysis cohorts before BAM tags are decoded in Low memory."""
    from services.read_sampling import decode_read_scope, name_hash
    ids = kwargs.get('read_ids')
    cap = int(getattr(state, 'max_working_reads', 0) or 0)
    if getattr(state.get_dataset(dataset_id), 'data_type', None) == 'bam_livelift' or getattr(state, 'performance', {}).get('effective') != 'low' or ids is None or not cap:
        return _build_working_set(state, dataset_id, chrom, start, end, **kwargs)
    selected = heapq.nsmallest(cap, set(map(str, ids)), key=lambda name: (name_hash(name), name))
    token = decode_read_scope.set(dict(only_ids=set(selected),
                                       raw_aliases={re.sub(r'_\d+$', '', name) for name in selected},
                                       max_records=cap))
    try:
        return _build_working_set(state, dataset_id, chrom, start, end,
                                  **{**kwargs, 'read_ids': selected, 'force_reload': True})
    finally:
        decode_read_scope.reset(token)
