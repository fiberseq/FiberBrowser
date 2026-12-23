"""Working-set construction and cache orchestration."""
from __future__ import annotations

from services.dataset_generation import dataset_generation
import atexit
import concurrent.futures
import os
import re
import time
import heapq
import threading
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from services.background_work import checkpoint
from services.byte_cache import ByteCache, retained_size
from services.read_columns import IntColumn, read_only, wrap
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
_COMPACT_MIN_BUDGET_BYTES = 512 * 1024 * 1024
_COMPACT_LOCK = threading.RLock()
_COMPACT_EXECUTOR: Optional[concurrent.futures.ThreadPoolExecutor] = None
_COMPACT_INFLIGHT: dict[tuple[int, object], concurrent.futures.Future] = {}


def _shutdown_compact_executor() -> None:
    global _COMPACT_EXECUTOR
    with _COMPACT_LOCK:
        ex = _COMPACT_EXECUTOR
        _COMPACT_EXECUTOR = None
        _COMPACT_INFLIGHT.clear()
    if ex is not None:
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


def _compact_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _COMPACT_EXECUTOR
    with _COMPACT_LOCK:
        if _COMPACT_EXECUTOR is None:
            _COMPACT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="fb-cache-compact",
            )
            atexit.register(_shutdown_compact_executor)
        return _COMPACT_EXECUTOR


def _should_defer_pack(state, cache, reads, *, lifted: bool = False) -> bool:
    """Return True when a deep interactive cohort can be retained raw first and compacted off-thread."""
    if not isinstance(cache, ByteCache):
        return False
    if not isinstance(reads, list) or len(reads) < 4096:
        return False
    if lifted or bounded_analysis.get():
        return False
    if getattr(state, "performance", {}).get("effective") == "low":
        return False
    if cache.max_bytes < _COMPACT_MIN_BUDGET_BYTES:
        return False
    first = reads[0]
    if isinstance(first, dict) and first.get("live_lift"):
        return False
    return True


def _raw_entry_reads(entry, *, is_working_set: bool = False):
    if not isinstance(entry, tuple) or not entry:
        return None, None
    obj = entry[0]
    if is_working_set:
        if isinstance(obj, WorkingSet) and isinstance(obj.reads, list) and len(obj.reads) >= 4096:
            return obj.reads, obj
        return None, None
    if isinstance(obj, list) and len(obj) >= 4096:
        return obj, obj
    return None, None


def _submit_entry_compaction(
    state,
    cache: ByteCache,
    key,
    entry,
    *,
    display_index: bool,
    is_working_set: bool = False,
):
    raw_reads, orig_obj = _raw_entry_reads(entry, is_working_set=is_working_set)
    if raw_reads is None:
        return None
    token = (id(cache), key)
    with _COMPACT_LOCK:
        existing = _COMPACT_INFLIGHT.get(token)
        if existing is not None:
            return existing
        ex = _compact_executor()

        def _compact_one():
            try:
                cache_lock, _ = _broad_cache_sync(state)
                with cache_lock:
                    cur = cache.get(key)
                    if cur is None or not isinstance(cur, tuple) or not cur or cur[0] is not orig_obj:
                        return
                packed = pack_reads(raw_reads, display_index=display_index, parallel=True)
                if packed is raw_reads:
                    return
                if not is_working_set and display_index and isinstance(packed, PackedReads):
                    with cache_lock:
                        hot_map = getattr(state, "_broad_hot_indices", None)
                        hot_indices = hot_map.pop(key, None) if isinstance(hot_map, dict) else None
                    if hot_indices:
                        packed.seed_selected(raw_reads, hot_indices)
                if is_working_set:
                    import copy as _copy
                    ws_copy = _copy.copy(orig_obj)
                    ws_copy.reads = packed
                    new_val = (ws_copy, entry[1])
                else:
                    new_val = (packed, entry[1])
                with cache_lock:
                    cache.replace_in_place(key, new_val, expected=orig_obj)
            except Exception:
                pass
            finally:
                with _COMPACT_LOCK:
                    _COMPACT_INFLIGHT.pop(token, None)

        fut = ex.submit(_compact_one)
        _COMPACT_INFLIGHT[token] = fut
        return fut


def compact_stale_cache_entries(
    state,
    cache,
    *,
    display_index: bool,
    keep_key=None,
    dataset_id: Optional[str] = None,
    is_working_set: bool = False,
    min_fill_ratio: float = 0.0,
) -> list:
    """Schedule background compaction for any raw entries in ``cache`` other than ``keep_key``.

    When ``dataset_id`` is provided, only compacts stale raw entries belonging to that
    dataset so loading a co-displayed companion dataset never compacts the primary
    dataset's active hot view. When ``min_fill_ratio > 0``, skips proactive compaction
    while ``cache.retained_bytes`` is below that fraction of ``cache.max_bytes``.
    """
    if not isinstance(cache, ByteCache) or cache.max_bytes < _COMPACT_MIN_BUDGET_BYTES:
        return []
    cache_lock, _ = _broad_cache_sync(state)
    with cache_lock:
        if min_fill_ratio > 0.0 and cache.retained_bytes < int(cache.max_bytes * min_fill_ratio):
            return []
        items = []
        for k, v in list(cache.items()):
            if k == keep_key:
                continue
            if dataset_id is not None and not (isinstance(k, tuple) and k and k[0] == dataset_id):
                continue
            if is_working_set and isinstance(k, tuple) and k and isinstance(k[-1], tuple) and k[-1] and k[-1][0] == "scoped-read-ids":
                continue
            items.append((k, v))
    futures = []
    for k, v in items:
        fut = _submit_entry_compaction(
            state, cache, k, v,
            display_index=display_index,
            is_working_set=is_working_set,
        )
        if fut is not None:
            futures.append(fut)
    return futures


def _prepare_deferred_store(
    state,
    cache: ByteCache,
    key,
    entry,
    *,
    display_index: bool,
    is_working_set: bool = False,
) -> bool:
    """Ensure ``entry`` fits raw in ``cache`` without evicting older raw entries that are compacting.

    Returns True if ``entry`` can be stored raw immediately; False if the caller should pack synchronously.
    """
    incoming_size = retained_size(key) + retained_size(entry) + 128
    if incoming_size > cache.max_bytes:
        return False
    cache_lock, _ = _broad_cache_sync(state)
    with cache_lock:
        existing_size = cache._sizes.get(key, 0)
        projected = cache.retained_bytes - existing_size + incoming_size
    if projected <= cache.max_bytes:
        return True
    futures = compact_stale_cache_entries(
        state, cache,
        display_index=display_index,
        keep_key=key,
        is_working_set=is_working_set,
    )
    for fut in futures:
        checkpoint()
        try:
            fut.result()
        except Exception:
            pass
        with cache_lock:
            existing_size = cache._sizes.get(key, 0)
            if cache.retained_bytes - existing_size + incoming_size <= cache.max_bytes:
                return True
    with cache_lock:
        existing_size = cache._sizes.get(key, 0)
        return cache.retained_bytes - existing_size + incoming_size <= cache.max_bytes


# Independent cross-namespace filter groups (e.g. qualified alignment-record + QNAME restrictions)
# evaluated against each row's complete identity keys BEFORE applying max_working_reads (Round 24 M2).
conjunctive_filter_groups: ContextVar[Optional[tuple[frozenset[str], ...]]] = ContextVar("conjunctive_filter_groups", default=None)
# Excluded read identities (e.g. Hide read in cluster refill) filtered BEFORE fitted-member reservation
# and working-set capping so excluded reads never consume cap slots (Round 26 M4).
excluded_read_ids: ContextVar[Optional[frozenset[str]]] = ContextVar("excluded_read_ids", default=None)
# Complete structured read-scope predicate (including union_scopes, conjunctive filter_groups,
# exactness, and exclusions) evaluated BEFORE working-set caps and sampling (Round 36 H3 & M2).
structured_read_scope: ContextVar[Optional[dict]] = ContextVar("structured_read_scope", default=None)


@contextmanager
def preserving_structured_read_scope(scope: Optional[dict]):
    """Evaluate a compiled structured scope predicate against complete row identities before working-set caps."""
    if scope is None:
        yield
        return
    from services.read_selection import compile_scope_predicate, validate_scope_dict
    compiled = compile_scope_predicate(validate_scope_dict(scope))
    token = structured_read_scope.set(compiled)
    try:
        yield
    finally:
        structured_read_scope.reset(token)


@contextmanager
def preserving_conjunctive_filter_groups(groups):
    """Evaluate every group in ``groups`` against complete row identity keys before working-set caps."""
    normalized = tuple(frozenset(str(x) for x in g if x) for g in (groups or ()) if g is not None)
    token = conjunctive_filter_groups.set(normalized if normalized else None)
    try:
        yield
    finally:
        conjunctive_filter_groups.reset(token)


@contextmanager
def excluding_read_ids(ids):
    """Drop excluded read identities before fitted-member preservation and working-set capping (Round 26 M4)."""
    normalized = frozenset(str(x) for x in (ids or ()) if x)
    token = excluded_read_ids.set(normalized if normalized else None)
    try:
        yield
    finally:
        excluded_read_ids.reset(token)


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
                             epoch: Optional[tuple] = None, *, lifted: bool = False):
    from services.read_sampling import decode_read_scope
    if decode_read_scope.get() is not None:
        return  # An explicit capped cohort must never populate an unfiltered key.
    # Packing can take time; don't hold the navigation cache lock while doing
    # it, and don't publish a cohort whose source changed during the work.
    defer = (
        _should_defer_pack(state, state._broad_cache, reads, lifted=lifted)
        and _prepare_deferred_store(state, state._broad_cache, key, (reads, 0.0), display_index=True)
    )
    if defer:
        retained = reads
    else:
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
    ds_map = getattr(state, "datasets", None) or {}
    non_pool_ids = [
        did for did in getattr(state, "dataset_order", ())
        if not isinstance(getattr(ds_map.get(did), "read_pool", None), dict)
    ]
    sources = dataset_identity(state, non_pool_ids)
    if sources:
        token += ("sources", sources)
    from services.read_route_helpers import unclipped_spans
    if unclipped_spans.get():
        token += ("unclipped_spans",)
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
    if outside:
        token = token + ("pins", tuple(outside))
    fitted_keep = _raw_qnames_for_preserve(refill_fitted_ids.get())
    if fitted_keep:
        outside_fitted = sorted(q for q in fitted_keep
                                if not (keeps(q, int(sample_level)) and keeps(re.sub(r"_\d+$", "", q), int(sample_level))))
        if outside_fitted:
            token = token + ("refill_fitted", tuple(outside_fitted))
    return token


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


@lru_cache(maxsize=256)
def _expand_layer_key_cached(layer_key: tuple[str, ...]) -> frozenset[str]:
    expanded = {str(name) for name in layer_key}
    if "fire" in expanded:
        expanded.add("msp")
    if "msp" in expanded:
        expanded.add("fire")
    return frozenset(expanded)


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
    req = requested_layer_key if type(requested_layer_key) is tuple else tuple(requested_layer_key)
    cached = cached_layer_key if type(cached_layer_key) is tuple else tuple(cached_layer_key)
    return _expand_layer_key_cached(req).issubset(_expand_layer_key_cached(cached))


def layer_key_includes(layer_key: LayerKey, *names: str) -> bool:
    if layer_key is None:
        return True
    if layer_key == ():
        return False
    key = layer_key if type(layer_key) is tuple else tuple(layer_key)
    allowed = _expand_layer_key_cached(key)
    return any(str(name) in allowed for name in names)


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
                              min_footprints, terminal_bp, hide_uncalled=True, exact_read_ids=False,
                              allow_display_sample=True):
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
        # Display-sample caches hash BAM read names independently and can only
        # guarantee completeness for exact-ID scopes (not open-ended alias-aware
        # scopes where r_9 could falsely satisfy r while r itself was dropped).
        tokens = ([token] if (level and allow_display_sample and exact_read_ids) else []) + (list(dict.fromkeys(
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
            exact_ids = bool(exact_read_ids) or (len(token) >= 3 and token[-3] == 'cluster_sample_v1')
            if getattr(dataset, "data_type", None) == "bam_livelift":
                from services.lift.cohort import analysis_id
                names = (key for r in reads for key in (r.get("id", ""), analysis_id(r, dataset.live_lift.settings)))
            elif isinstance(reads, PackedReads):
                index = getattr(reads, "_display_index", None)
                if index is not None:
                    names = (
                        key
                        for row in index.metadata
                        for key in (str(row.get("id", "")), str(row.get("analysis_id") or ""))
                        if key
                    )
                else:
                    names = reads.read_ids()
            else:
                names = (
                    key
                    for r in reads
                    for key in (str(r.get("id", "")), str(r.get("analysis_id") or ""))
                    if key
                )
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


def _filter_pool_reads_from_source_broad(
    src_reads,
    src_key: tuple,
    *,
    broad_start: int,
    broad_end: int,
    pool_windows: list[tuple[int, int]],
    members: frozenset[str],
    sampler,
    sample_level: int,
):
    """Project an unmaterialized read-pool's members directly out of the source dataset's warm broad cache.

    Every kept read must belong to `members`, have BAM alignment coordinates overlapping `pool_windows`
    (its admission window), AND overlap `[broad_start, broad_end)` (preserving alignment tails outside
    `pool_windows` identically to the materialized subset BAM). Returns None if exact alignment bounds
    are unavailable on any member so caller can fall back cleanly.
    """
    from services.read_sampling import SampledReads

    src_bc_start = int(src_key[2])
    shift = src_bc_start - int(broad_start)
    use_sampler = sampler is not None and (sample_level > 0 or getattr(sampler, "only_ids", None) is not None)

    def _overlaps_pool(abs_lo: int, abs_hi: int) -> bool:
        for w_lo, w_hi in pool_windows:
            if abs_lo < w_hi and abs_hi > w_lo:
                return True
        return False

    def _shift_read(read: dict) -> dict:
        if shift == 0:
            return read
        out = shift_compact_read(read, shift)
        for pkey in ("possible_deam_ct", "possible_deam_ga"):
            if pkey in read and read[pkey]:
                out[pkey] = [int(p) + shift for p in read[pkey]]
        return out

    kept_reads: list[dict] = []
    skipped_starts: list[int] = []
    skipped_ends: list[int] = []
    kept_starts: list[int] = []
    kept_ends: list[int] = []

    if isinstance(src_reads, PackedReads):
        display_index = getattr(src_reads, "_display_index", None)
        meta_list = display_index.metadata if display_index is not None else None
        if meta_list is None or len(meta_list) != len(src_reads):
            return None
        kept_indices: list[int] = []
        for idx, meta in enumerate(meta_list):
            qname = meta.get("id", "")
            if qname not in members:
                continue
            rs = meta.get("reference_start")
            re_ = meta.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                return None
            if re_ <= broad_start or rs >= broad_end or not _overlaps_pool(rs, re_):
                continue
            if use_sampler and not sampler.keep(qname):
                skipped_starts.append(rs)
                skipped_ends.append(re_)
                continue
            if use_sampler:
                kept_starts.append(rs)
                kept_ends.append(re_)
            kept_indices.append(idx)
        hydrated = src_reads.take(kept_indices) if kept_indices else {}
        for idx in kept_indices:
            read = hydrated.get(idx)
            if read is None:
                continue
            kept_reads.append(_shift_read(read))
    else:
        for read in src_reads:
            rid = read.get("id", "")
            if rid not in members:
                continue
            rs = read.get("reference_start")
            re_ = read.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                return None
            if re_ <= broad_start or rs >= broad_end or not _overlaps_pool(rs, re_):
                continue
            if use_sampler and not sampler.keep(rid):
                skipped_starts.append(rs)
                skipped_ends.append(re_)
                continue
            if use_sampler:
                kept_starts.append(rs)
                kept_ends.append(re_)
            kept_reads.append(_shift_read(read))

    if use_sampler:
        return SampledReads(
            kept_reads,
            level=sampler.level,
            skipped_starts=skipped_starts,
            skipped_ends=skipped_ends,
            kept_starts=kept_starts,
            kept_ends=kept_ends,
        )
    return kept_reads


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
    state=None,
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
        keep_ids = set(pins) | {re.sub(r'_\d+$', '', p) for p in pins} | _raw_qnames_for_preserve(refill_fitted_ids.get())
        from services.read_sampling import decode_read_scope
        scope = decode_read_scope.get()
        sampler = Sampler(sample_level or 1, keep_ids=keep_ids, **(scope or {})) if sample_level or scope is not None else None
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
        keep_ids = set(pins) | {re.sub(r'_\d+$', '', pin) for pin in pins} | _raw_qnames_for_preserve(refill_fitted_ids.get())
        from services.read_sampling import decode_read_scope
        raw_scope = decode_read_scope.get()
        scope_telemetry = raw_scope.get("_telemetry") if isinstance(raw_scope, dict) else None
        scope = ({k: v for k, v in raw_scope.items() if k != "_telemetry"} if isinstance(raw_scope, dict) else raw_scope)
        from services.cluster_sample import cluster_sample_scope
        cluster_sample = cluster_sample_scope.get()
        if cluster_sample is not None:
            scope = dict(only_ids=cluster_sample.names, exact_ids=True)
        sampler = Sampler(sample_level or 1, keep_ids=keep_ids, **(scope or {})) if sample_level or scope is not None else None
        derived_paths = _derived_layer_paths_for_request(dataset, layer_key) if include_layers else []
        if getattr(dataset, "is_unmaterialized_pool", None) and dataset.is_unmaterialized_pool() and state is not None:
            from services.read_pools import get_pool_record, pool_chrom_windows, pool_clipped_windows, source_cache_matches_pool
            from services.read_policy import ReadPolicy
            from services.signal_evidence import given_max_terminal_gap
            rec = get_pool_record(state, dataset_id)
            if rec is not None:
                chrom_wins = pool_chrom_windows(rec.windows, chrom)
                if not chrom_wins:
                    return SampledReads([], level=sampler.level) if sampler is not None else []
                clipped = pool_clipped_windows(rec.windows, chrom, broad_start, broad_end)
                cur_policy = ReadPolicy.capture(state)
                if (
                    len(rec.admissions) == 1
                    and cur_policy.as_dict() == rec.source_policy
                    and rec.exact_qname_only
                ):
                    src_id = rec.metadata.get("source_dataset_id")
                    has_direct_opts = bool(
                        (bam_read_options or {}).get("include_cigar")
                        or (bam_read_options or {}).get("hide_terminal_gaps")
                        or (bam_read_options or {}).get("spanning_only")
                        or (bam_read_options or {}).get("include_sv_seq")
                        or ((bam_read_options or {}).get("min_fp_quality") or 0) > 0
                    )
                    gap_aligned = (cur_policy.max_terminal_gap == 0) or (given_max_terminal_gap() == cur_policy.max_terminal_gap)
                    if (
                        src_id
                        and source_cache_matches_pool(state, rec)
                        and gap_aligned
                        and not has_direct_opts
                        and not derived_paths
                        and not getattr(dataset, "molecule_groups", None)
                    ):
                        from services.compact_read_loader import short_terminal_footprint_bp_for
                        tbp = short_terminal_footprint_bp if short_terminal_footprint_bp is not None else short_terminal_footprint_bp_for(state)
                        src_token = read_load_token(state, chrom, tbp, sample_level=0)
                        pool_span_start, pool_span_end = chrom_wins[0][0], chrom_wins[-1][1]
                        lookup_spans = [(pool_span_start, pool_span_end)]
                        if len(clipped) == 1 and clipped[0][0] <= broad_start and clipped[0][1] >= broad_end and (broad_start, broad_end) != (pool_span_start, pool_span_end):
                            lookup_spans.append((broad_start, broad_end))
                        src_reads, src_key = None, None
                        for l_start, l_end in lookup_spans:
                            src_reads, src_key = find_broad_cache_entry(
                                state, src_id, chrom, l_start, l_end,
                                include_methylation, layer_key, time.time(),
                                include_layer_qualities=include_layer_qualities,
                                infer_legacy_layers=infer_legacy_layers,
                                legacy_nuc_min_size=legacy_nuc_min_size,
                                min_footprints=min_footprints,
                                load_token=src_token,
                                hide_uncalled=hide_uncalled,
                            )
                            if src_reads is not None and src_key is not None:
                                break
                        if src_reads is not None and src_key is not None:
                            projected = _filter_pool_reads_from_source_broad(
                                src_reads, src_key, broad_start=broad_start, broad_end=broad_end,
                                pool_windows=chrom_wins, members=rec.members, sampler=sampler,
                                sample_level=sample_level,
                            )
                            if projected is not None:
                                return projected
                    # Tier 2: decode only pool members straight from native source BAM(s) when
                    # either (a) [broad_start, broad_end) covers all pool admission windows on chrom
                    # (fetching_edges(chrom_wins) returns every admitted read including tails), or
                    # (b) [broad_start, broad_end) is strictly inside the pool admission windows
                    # (every overlapping read is guaranteed to overlap an admission window).
                    # Partial/outside tail queries fall through to lazy BAM materialization for exactness.
                    tier2_exact = (
                        clipped == chrom_wins
                        or (len(clipped) == 1 and clipped[0][0] <= broad_start and clipped[0][1] >= broad_end)
                    )
                    if tier2_exact:
                        from services.read_edge_cache import fetching_edges
                        pool_sampler = Sampler(
                            sample_level or 0,
                            keep_ids=keep_ids,
                            pool_members=rec.members,
                            **(scope or {}),
                        )
                        all_reads = []
                        with sampling(pool_sampler), fetching_edges(clipped):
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
                            for bam_path in rec.source_paths:
                                all_reads.extend(build_bam_reads(bam_path, chrom, broad_start, broad_end, **options))
                        if getattr(dataset, "molecule_groups", None):
                            from services.differences.native import qualified_display_rows
                            all_reads = qualified_display_rows(all_reads, dataset)
                        if sampler is not None:
                            all_reads = SampledReads(
                                all_reads, level=pool_sampler.level,
                                skipped_starts=pool_sampler.skipped_starts,
                                skipped_ends=pool_sampler.skipped_ends,
                                kept_starts=pool_sampler.kept_starts,
                                kept_ends=pool_sampler.kept_ends,
                            )
                        from services.background_work import is_interactive_read
                        if is_interactive_read() and isinstance(all_reads, list):
                            from services.compact_read_loader import _lift_columns
                            for read in all_reads:
                                _lift_columns(read)
                        return all_reads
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
            if isinstance(scope_telemetry, dict):
                scope_telemetry.setdefault("admitted", set()).update(sampler.admitted_names)
                if sampler.cap_rejected:
                    scope_telemetry["cap_rejected"] = True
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
        if (is_interactive_read() and isinstance(all_reads, list) and all_reads
                and not any(type(v) is IntColumn for r in all_reads[:16] for v in r.values())):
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
    expected_generation: Optional[int] = None,
    expected_epoch: Optional[tuple] = None,
    expected_load_token: Optional[tuple] = None,
) -> tuple[Optional[list[dict]], Optional[tuple]]:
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
    load_token = (
        expected_load_token
        if expected_load_token is not None
        else read_load_token(state, chrom, short_terminal_footprint_bp, sample_level=sample_level)
    )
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
    generation = (
        expected_generation
        if expected_generation is not None
        else dataset_generation(state, dataset_id)
    )
    epoch = (
        expected_epoch
        if expected_epoch is not None
        else layer_epoch(state, dataset_id, layer_key)
    )
    from services.read_stream import is_prefetch
    # A foreground request must never wait for a speculative worker that is
    # paused to give that very request priority. Completed entries are shared.
    # (A load started before its layers changed is not joined: ``epoch``.)
    inflight_key = exact_key + (("generation", generation), ("prefetch", is_prefetch()), ("layers", epoch))

    from services.background_work import checkpoint
    while True:
        checkpoint()
        with cache_lock:
            if expected_generation is not None and dataset_generation(state, dataset_id) != generation:
                return None, None
            if expected_epoch is not None and layer_epoch(state, dataset_id, layer_key) != epoch:
                return None, None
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
            from services.server_activity import waiting_on_lock
            with waiting_on_lock("Waiting for another read load…"):
                while not event.wait(0.25):
                    checkpoint()
            continue

        try:
            if not bounded_analysis.get() and getattr(state, "performance", {}).get("effective") != "low":
                # Compact previously hot raw entries for THIS dataset off-thread while its new
                # decode runs in worker processes so older views shrink with zero GIL contention
                # against foreground scans/clusters, without compacting co-loaded companion datasets.
                compact_stale_cache_entries(
                    state, state._broad_cache, display_index=True, keep_key=exact_key, dataset_id=dataset_id,
                )
                if hasattr(state, "_working_set_cache"):
                    compact_stale_cache_entries(
                        state, state._working_set_cache, display_index=False, dataset_id=dataset_id, is_working_set=True,
                    )
            from services.server_activity import track_phase_or_activity
            with track_phase_or_activity("working_set", "Loading reads…", state=state, dataset=dataset_id, phase="building working set"):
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
                    state=state,
                )
            is_lifted_ds = getattr(dataset, "data_type", None) == "bam_livelift"
            retained = _store_broad_cache_entry(state, exact_key, loaded_reads, generation, epoch, lifted=is_lifted_ds)
            log_working_set_diagnostic(
                f"  Broad cache stored: {dataset_id} {len(loaded_reads)} reads"
            )
            if isinstance(loaded_reads, list) and not is_lifted_ds and not bounded_analysis.get():
                return loaded_reads, exact_key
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
    if layer_key == ():
        def include_primary_only(name: str) -> bool:
            return name == 'intervals' or name == 'live_lift'
        return include_primary_only
    key = layer_key if type(layer_key) is tuple else tuple(layer_key)
    allowed = _expand_layer_key_cached(key)
    allow_fire = 'fire' in allowed

    def include(name: str) -> bool:
        if name == 'intervals' or name == 'live_lift':
            return True
        if name == 'fire':
            return allow_fire
        return name in allowed
    return include


def _read_viewport_bounds(read: dict, viewport_offset: int, region_width: int,
                          layer_key: LayerKey = None, *, geom_filter=None) -> Optional[tuple[int, int, bool]]:
    # An offscreen call beyond a deletion or a distant layer must not extend
    # this view's read across an empty edge. Count the same geometry a cold,
    # viewport-sized load would retain: only the layers this request shows (a
    # broad load cached for more layers is reused for fewer).
    include = geom_filter if geom_filter is not None else geometry_filter(layer_key)
    absolute_bounds = compact_read_bounds(read, viewport_offset, viewport_offset + region_width,
                                          include=include)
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
    if not len(arr):
        empty = np.empty(0, dtype=np.int64)
        return empty, empty, empty, empty
    rel_start = arr[:, 0] - viewport_offset
    rel_end = arr[:, 1] - viewport_offset
    clipped_start = np.maximum(rel_start, 0)
    clipped_end = np.minimum(rel_end, region_width)
    keep = clipped_end > clipped_start
    if calls:
        marker = ~keep & (rel_start == rel_end) & (rel_start >= 0) & (rel_start <= region_width)
        if marker.any():
            for i in np.flatnonzero(marker).tolist():
                marker[i] = i < len(calls) and calls[i] is not None
            keep |= marker
    kept = np.flatnonzero(keep)
    return kept, clipped_start[kept], clipped_end[kept], arr[kept, 2]


def _project_primary_intervals(read: dict, viewport_offset: int, region_width: int, *, index_intervals=True,
                               sources_out: Optional[list] = None, preserve_columns: bool = False):
    """``sources_out``: receives the kept intervals' ``source_intervals`` rows (whole spans), re-based."""
    src = read.get("source_intervals") if sources_out is not None else None
    raw_intervals = read.get("intervals")
    if type(raw_intervals) is IntColumn and raw_intervals.width is not None and raw_intervals.width >= 3:
        arr = raw_intervals.array
        qualities = read.get("qualities")
        if not len(arr):
            return (), ([] if qualities is not None else None)
        if src is None:
            s0, e0 = arr[:, 0], arr[:, 1]
            if (int(s0.min()) >= viewport_offset and int(e0.max()) <= viewport_offset + region_width
                    and bool((e0 > s0).all())):
                use_col = preserve_columns and len(arr) >= 4
                if viewport_offset == 0 and arr.shape[1] == 3:
                    adjusted_intervals = raw_intervals if use_col else tuple(map(tuple, arr.tolist()))
                else:
                    out = arr[:, :3].copy()
                    if viewport_offset:
                        out[:, :2] -= viewport_offset
                    adjusted_intervals = wrap(read_only(out)) if use_col else tuple(map(tuple, out.tolist()))
                if qualities is None:
                    return adjusted_intervals, None
                n_pos = int((arr[:, 2] > 0).sum())
                return adjusted_intervals, list(qualities[:n_pos])

    def keep_source(idx, clipped):
        if src is not None:
            row = src[idx] if idx < len(src) else clipped
            sources_out.append([int(row[0]) - (viewport_offset if idx < len(src) else 0),
                                int(row[1]) - (viewport_offset if idx < len(src) else 0), int(row[2])])
    column = _column_view(raw_intervals, viewport_offset, region_width,
                          ((read.get("live_lift") or {}).get("calls") or {}).get("intervals") or ())
    if column is not None:
        # The loop below on the column's array (same intervals, qualities and types).
        kept, starts, ends, sizes = column
        if src is not None:
            for idx, a, b, c in zip(kept.tolist(), starts.tolist(), ends.tolist(), sizes.tolist()):
                keep_source(idx, (a, b, c))
        qualities = read.get("qualities")
        if preserve_columns and len(starts) >= 4:
            adjusted_intervals = _stacked_column(starts, ends, sizes)
        else:
            adjusted_intervals = tuple(zip(starts.tolist(), ends.tolist(), sizes.tolist()))
        if qualities is None:
            return adjusted_intervals, None
        import numpy as np
        positive = raw_intervals.array[:, 2] > 0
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
        intervals = raw_intervals or []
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
        keep_source(idx, (clipped_start, clipped_end, size))
        if is_positive and qualities is not None and positive_index < len(qualities):
            adjusted_qualities.append(qualities[positive_index])

    if preserve_columns and len(adjusted_intervals) >= 4:
        import numpy as np
        try:
            arr_out = np.asarray(adjusted_intervals)
            if arr_out.dtype == np.int64 and arr_out.ndim == 2:
                return wrap(read_only(arr_out)), adjusted_qualities if qualities is not None else None
        except (ValueError, OverflowError):
            pass
    return tuple(adjusted_intervals), adjusted_qualities if qualities is not None else None


def _project_positions(positions, viewport_offset: int, region_width: int, *, preserve_columns: bool = False):
    if type(positions) is IntColumn and positions.width is None:
        arr = positions.array
        if not len(arr):
            return []
        if viewport_offset == 0:
            lo, hi = int(arr.min()), int(arr.max())
            if lo >= 0 and hi < region_width:
                return positions if preserve_columns else arr.tolist()
            if hi < 0 or lo >= region_width:
                return []
            sub = arr[(arr >= 0) & (arr < region_width)]
            return wrap(read_only(sub)) if preserve_columns else sub.tolist()
        rel = arr - viewport_offset
        lo, hi = int(rel.min()), int(rel.max())
        if lo >= 0 and hi < region_width:
            return wrap(read_only(rel)) if preserve_columns else rel.tolist()
        if hi < 0 or lo >= region_width:
            return []
        sub = rel[(rel >= 0) & (rel < region_width)]
        return wrap(read_only(sub)) if preserve_columns else sub.tolist()
    adjusted = []
    for pos in positions or []:
        rel = pos - viewport_offset
        if 0 <= rel < region_width:  # half-open: the base at `end` is outside
            adjusted.append(rel)
    return adjusted


def _project_deam_events(events, viewport_offset: int, region_width: int, *, preserve_columns: bool = False):
    if type(events) is IntColumn and events.width == 2:
        arr = events.array
        if not len(arr):
            return []
        if viewport_offset == 0:
            pos = arr[:, 0]
            lo, hi = int(pos.min()), int(pos.max())
            if lo >= 0 and hi < region_width:
                return events if preserve_columns else arr.tolist()
            if hi < 0 or lo >= region_width:
                return []
            sub = arr[(pos >= 0) & (pos < region_width)]
            return wrap(read_only(sub)) if preserve_columns else sub.tolist()
        pos = arr[:, 0] - viewport_offset
        lo, hi = int(pos.min()), int(pos.max())
        if lo >= 0 and hi < region_width:
            out = arr.copy()
            out[:, 0] = pos
            return wrap(read_only(out)) if preserve_columns else out.tolist()
        if hi < 0 or lo >= region_width:
            return []
        keep = (pos >= 0) & (pos < region_width)
        out = arr[keep].copy()
        out[:, 0] = pos[keep]
        return wrap(read_only(out)) if preserve_columns else out.tolist()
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


def _stacked_column(starts, ends, sizes):
    """Row-format-2 ``IntColumn`` of ``[start, end, size]``, or ``[]`` when empty."""
    import numpy as np
    return wrap(read_only(np.stack((starts, ends, sizes), axis=1))) if len(starts) else []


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
    preserve_columns: bool = False,
) -> Optional[dict]:
    intervals = layer.get("intervals") or []
    adjusted_intervals = []
    kept_indices = None
    every_kept = False
    view_start = viewport_offset
    view_end = viewport_offset + region_width
    if type(intervals) is IntColumn and intervals.width is not None and intervals.width >= 3:
        arr = intervals.array
        if not len(arr):
            return None
        s0, e0 = arr[:, 0], arr[:, 1]
        if (int(s0.min()) >= viewport_offset and int(e0.max()) <= viewport_offset + region_width
                and bool((e0 > s0).all())):
            every_kept = True
            if viewport_offset == 0 and arr.shape[1] == 3:
                adjusted_intervals = intervals if preserve_columns else arr.tolist()
            else:
                out = arr[:, :3].copy()
                if viewport_offset:
                    out[:, :2] -= viewport_offset
                adjusted_intervals = wrap(read_only(out)) if preserve_columns else out.tolist()
            visible_range = ()
        else:
            column = _column_view(intervals, viewport_offset, region_width, calls)
            kept, starts, ends, sizes = column
            adjusted_intervals = _stacked_column(starts, ends, sizes) if preserve_columns else _stacked_rows(starts, ends, sizes)
            kept_indices = kept.tolist()
            visible_range = ()
    else:
        kept_indices = []
        if index_intervals and not calls:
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

    n_kept = len(adjusted_intervals)
    adjusted_layer = {"intervals": adjusted_intervals}
    source_intervals = layer.get("source_intervals")
    if source_intervals is not None:
        idx_iter = range(n_kept) if every_kept else kept_indices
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
            if idx < len(source_intervals) and source_intervals[idx] is not None
            else list(adjusted_intervals[position])
            for position, idx in enumerate(idx_iter)
        ]
    qualities = layer.get("qualities")
    if include_qualities and qualities is not None:
        every = every_kept or (len(kept_indices) == len(intervals) and (not kept_indices or kept_indices[-1] == len(kept_indices) - 1))
        adjusted_layer["qualities"] = [
            # Malformed short AQ tracks fail closed at the missing interval
            # instead of compressing later values onto the wrong calls.
            _whole_track(track, n_kept) if every else
            [track[idx] if idx < len(track) else 0 for idx in kept_indices]
            for track in qualities
        ]
    if include_qualities and layer.get("quality_names") is not None:
        adjusted_layer["quality_names"] = layer.get("quality_names")
    for meta_key in ("annotation_names", "circular_ids"):
        meta_values = layer.get(meta_key)
        if meta_values:
            idx_iter = range(n_kept) if every_kept else kept_indices
            projected_values = [
                str(meta_values[idx]) if idx < len(meta_values) else ""
                for idx in idx_iter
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


def _positive_primary_interval_payload(adjusted_intervals):
    if type(adjusted_intervals) is IntColumn and adjusted_intervals.width is not None and adjusted_intervals.width >= 3:
        arr = adjusted_intervals.array
        sub = arr[arr[:, 2] > 0, :3]
        if not len(sub):
            return []
        return wrap(read_only(sub if sub.base is None else sub.copy()))
    return [
        [int(start), int(end), int(size)]
        for start, end, size in adjusted_intervals
        if size > 0
    ]


_IDENTITY_KEYS = (
    "library_id", "source_path", "record_sha256", "alignment_occurrence",
    "reference_start", "reference_end", "alignment_orientation",
    "chemical_strand", "daf_strand", "strand", "_original_id", "_display_id",
    "alignment_spans", "signal",
    # st/SEQ strand disagreement and graph-lift provenance (record-level).
    "strand_conflict", "lift", "analysis_id", "_fiberbrowser_inferred_strand", "lift_flipped", "strand_frame",
    # SV events are in absolute reference coordinates: never shifted.
    "sv", "sv_evidence", "file_chrom",
    "aligned_blocks", "sv_segments", "sequence_span",
    "sv_alignments", "supplementary",
    # The molecule's scalars (nucmol / nfrmol: services/nuc/scalars.py), the same in every view, and the receipt
    # that its nucleosome groups are live outputs.
    "_fiberbrowser_scalars", "_fiberbrowser_nuc_without_calls", "nuc_live",
    # The dataset's regularity reference for the row's nucreg tiles (cluster fill, frac_above_ref).
    "_fiberbrowser_nucreg_ref",
    # A meta-locus row's provenance (site, real coordinates, shared flag) and its record's own read name.
    "meta", "source_id",
)

_EXACT_DROP_KEYS = frozenset({
    "_fiberbrowser_terminal_gaps",
    "_fiberbrowser_source_order",
    "_fiberbrowser_nuc_duplicates_primary",
})
_EXACT_NONEMPTY_KEYS = (
    "qualities", "methyl", "methyl_m6a", "methyl_m5c", "deam",
    "possible_deam_ct", "possible_deam_ga", "fire", "layers",
)
_EXACT_CANONICAL_KEYS = (
    "id", "intervals", *_IDENTITY_KEYS,
    "methyl", "methyl_m6a", "methyl_m5c", "deam",
    "possible_deam_ct", "possible_deam_ga",
    "qualities", "fire", "fire_quality_source", "layers",
)
_EXACT_ALLOWED_KEYS = frozenset(_EXACT_CANONICAL_KEYS) | _EXACT_DROP_KEYS
_EXACT_LAYER_ALLOWED_KEYS = frozenset({
    "intervals", "qualities", "quality_names", "scale", "params_digest", "lk", "pg", "quality_source",
})


def _exact_view_passthrough_read(
    read: dict,
    start: int,
    end: int,
    *,
    include_layer_qualities: bool = True,
) -> Optional[dict]:
    """Fast shallow passthrough for an exact-view BAM read whose alignment lies strictly inside ``(start, end)``.

    Returns an exact projected read dict (canonical key order, is_spanning guaranteed False) when every invariant
    matches ``project_broad_read_to_viewport(..., viewport_offset=0, preserve_columns=True)``; else None.
    """
    rs = read.get("reference_start")
    re_ = read.get("reference_end")
    if type(rs) is not int or type(re_) is not int or rs <= start or re_ >= end:
        return None
    if not read.get("intervals"):
        return None
    if not _EXACT_ALLOWED_KEYS.issuperset(read):
        return None
    for key in _EXACT_NONEMPTY_KEYS:
        if key in read and not read[key]:
            return None
    if "fire_quality_source" in read and not read.get("fire"):
        return None
    raw_layers = read.get("layers")
    cleaned_layers = None
    derived_layers = None
    if raw_layers:
        if include_layer_qualities:
            for layer_name, layer in raw_layers.items():
                if type(layer) is not dict or not _EXACT_LAYER_ALLOWED_KEYS.issuperset(layer):
                    return None
                ivs = layer.get("intervals")
                if not ivs:
                    return None
                if "qualities" in layer:
                    quals = layer["qualities"]
                    if quals is None:
                        if cleaned_layers is None:
                            cleaned_layers = dict(raw_layers)
                        cleaned_layers[layer_name] = {k: v for k, v in layer.items() if k != "qualities"}
                    else:
                        n = len(ivs)
                        if not all(type(track) is list and len(track) == n for track in quals):
                            return None
        else:
            cleaned_layers = {}
            for layer_name, layer in raw_layers.items():
                if type(layer) is not dict or not _EXACT_LAYER_ALLOWED_KEYS.issuperset(layer):
                    return None
                ivs = layer.get("intervals")
                if not ivs:
                    return None
                if layer_name == "nuc":
                    if nuc_layer_duplicates_primary(read):
                        if derived_layers is None:
                            derived_layers = ["nuc"]
                        else:
                            derived_layers.append("nuc")
                        continue
                    return None
                if "qualities" in layer or "quality_names" in layer:
                    cleaned_layers[layer_name] = {
                        k: v for k, v in layer.items()
                        if k != "qualities" and k != "quality_names"
                    }
                else:
                    cleaned_layers[layer_name] = layer
    adjusted = {k: read[k] for k in _EXACT_CANONICAL_KEYS if k in read}
    if cleaned_layers is not None:
        if cleaned_layers:
            adjusted["layers"] = cleaned_layers
        else:
            adjusted.pop("layers", None)
    if derived_layers:
        adjusted["derived_layers"] = derived_layers
    return adjusted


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
    geom_filter=None,
    preserve_columns: bool = False,
    elide_duplicate_nuc: bool = True,
) -> tuple[Optional[dict], bool]:
    """Project a broad-cache read into viewport-relative compact coordinates.
    ``bounds``: this read's ``_read_viewport_bounds`` for the same view and layers, when the caller has them."""
    checkpoint()
    if bounds is False:
        bounds = _read_viewport_bounds(read, viewport_offset, region_width, layer_key, geom_filter=geom_filter)
    if bounds is None:
        return None, False
    _read_start, _read_end, is_spanning = bounds
    primary_sources = [] if read.get("source_intervals") is not None else None
    adjusted_intervals, adjusted_qualities = _project_primary_intervals(
        read, viewport_offset, region_width, index_intervals=index_intervals,
        sources_out=primary_sources, preserve_columns=preserve_columns)

    adjusted_read = {"id": read["id"], "intervals": adjusted_intervals}
    if primary_sources is not None and len(primary_sources) == len(adjusted_intervals):
        adjusted_read["source_intervals"] = primary_sources
    # These identify the source alignment, not viewport-relative geometry.
    # Keep them unchanged so consensus overlays cannot cross-project between
    # same-QNAME records after a broad-cache read is cropped.
    for identity_key in _IDENTITY_KEYS:
        if identity_key in read:
            adjusted_read[identity_key] = read[identity_key]
    if include_methylation:
        if read.get("methyl"):
            projected_methyl = _project_positions(
                read["methyl"], viewport_offset, region_width, preserve_columns=preserve_columns
            )
            if projected_methyl:
                adjusted_read["methyl"] = projected_methyl
        if read.get("methyl_m6a"):
            projected_m6a = _project_positions(
                read["methyl_m6a"], viewport_offset, region_width, preserve_columns=preserve_columns
            )
            if projected_m6a:
                adjusted_read["methyl_m6a"] = projected_m6a
        if read.get("methyl_m5c"):
            projected_m5c = _project_positions(
                read["methyl_m5c"], viewport_offset, region_width, preserve_columns=preserve_columns
            )
            if projected_m5c:
                adjusted_read["methyl_m5c"] = projected_m5c
        if read.get("deam"):
            projected_deam = _project_deam_events(
                read["deam"], viewport_offset, region_width, preserve_columns=preserve_columns
            )
            if projected_deam:
                adjusted_read["deam"] = projected_deam
        if read.get("possible_deam_ct"):
            projected_ct = _project_positions(
                read["possible_deam_ct"], viewport_offset, region_width, preserve_columns=preserve_columns
            )
            if projected_ct:
                adjusted_read["possible_deam_ct"] = projected_ct
        if read.get("possible_deam_ga"):
            projected_ga = _project_positions(
                read["possible_deam_ga"], viewport_offset, region_width, preserve_columns=preserve_columns
            )
            if projected_ga:
                adjusted_read["possible_deam_ga"] = projected_ga
        # Recompute generic `methyl` from the cropped typed signals (m6A -> m5C -> deam)
        # when cropping emptied the primary generic list, matching compact_read_loader.py.
        if not adjusted_read.get("methyl"):
            if adjusted_read.get("methyl_m6a"):
                adjusted_read["methyl"] = adjusted_read["methyl_m6a"] if preserve_columns else list(adjusted_read["methyl_m6a"])
            elif adjusted_read.get("methyl_m5c"):
                adjusted_read["methyl"] = adjusted_read["methyl_m5c"] if preserve_columns else list(adjusted_read["methyl_m5c"])
            elif adjusted_read.get("deam"):
                deam_vals = adjusted_read["deam"]
                adjusted_read["methyl"] = [int(p) for p in deam_vals.array[:, 0]] if hasattr(deam_vals, "array") else [p for p, _ in deam_vals]
    if adjusted_qualities:
        adjusted_read["qualities"] = adjusted_qualities
    live_lift = read.get("live_lift")
    lift_calls = (live_lift.get("calls") or {}) if live_lift else None
    allowed_layers = (None if layer_key is None else frozenset() if layer_key == ()
                      else _expand_layer_key_cached(layer_key if type(layer_key) is tuple else tuple(layer_key)))
    fire_raw = read.get("fire")
    if fire_raw and (allowed_layers is None or "fire" in allowed_layers):
        adjusted_fire = []
        calls = (lift_calls.get("fire") or ()) if lift_calls is not None else ()
        if type(fire_raw) is IntColumn and fire_raw.width is not None and fire_raw.width >= 3:
            arr = fire_raw.array
            if len(arr):
                s0, e0 = arr[:, 0], arr[:, 1]
                if (int(s0.min()) >= viewport_offset and int(e0.max()) <= viewport_offset + region_width
                        and bool((e0 > s0).all())):
                    if viewport_offset == 0 and arr.shape[1] == 3:
                        adjusted_fire = fire_raw if preserve_columns else arr.tolist()
                    else:
                        out = arr[:, :3].copy()
                        if viewport_offset:
                            out[:, :2] -= viewport_offset
                        adjusted_fire = wrap(read_only(out)) if preserve_columns else out.tolist()
                else:
                    _kept, starts, ends, sizes = _column_view(fire_raw, viewport_offset, region_width, calls)
                    adjusted_fire = _stacked_column(starts, ends, sizes) if preserve_columns else _stacked_rows(starts, ends, sizes)
        else:
            for i, iv in enumerate(fire_raw):
                clipped = _clip_interval_to_viewport(iv, viewport_offset, region_width,
                                                     call=calls[i] if i < len(calls) else None)
                if clipped is not None:
                    adjusted_fire.append([clipped[0], clipped[1], clipped[2]])
        if adjusted_fire:
            adjusted_read["fire"] = adjusted_fire
            if read.get("fire_quality_source"):
                adjusted_read["fire_quality_source"] = read["fire_quality_source"]
    raw_layers = read.get("layers")
    if (allowed_layers is None or allowed_layers) and raw_layers:
        adjusted_layers = {}
        derived_layers = []
        positive_primary_intervals = None
        for layer_name, layer in raw_layers.items():
            if allowed_layers is not None and layer_name not in allowed_layers:
                continue
            if elide_duplicate_nuc and layer_name == "nuc" and not live_lift and not include_layer_qualities and nuc_layer_duplicates_primary(read):
                derived_layers.append("nuc")
                continue
            adjusted_layer = _project_layer_intervals(
                layer,
                viewport_offset,
                region_width,
                include_qualities=include_layer_qualities,
                index_intervals=index_intervals,
                calls=(lift_calls.get(f"layer:{layer_name}") or ()) if lift_calls is not None else (),
                preserve_columns=preserve_columns,
            )
            if adjusted_layer is not None:
                if elide_duplicate_nuc and layer_name == "nuc" and not live_lift and not include_layer_qualities:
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


def _span_row_identity(read: dict) -> tuple:
    return (
        str(read.get("id")), read.get("reference_start"), read.get("reference_end"), read.get("strand"),
        read.get("segment"), read.get("flag"), read.get("is_supplementary"),
        read.get("library_id"), read.get("record_sha256"), read.get("alignment_occurrence"),
        read.get("source_index"), read.get("library"), read.get("source_id"),
    )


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
    methylation_reparse_out: Optional[list] = None,
    broad_cache_key: Optional[tuple] = None,
    exact_read_ids: bool = False,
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
    # Single-pass alias resolution for ordinary (non-exact) read_ids (Round 28 M5):
    # strip at most one numeric segment suffix from each ordinary ID (r_1_2 -> r_1, never chaining to r,
    # and never cross-matching siblings like read_0010 -> read_0003), while exact_read_ids=True enforces
    # strict identity matching in all memory modes.
    if read_id_set is not None:
        from services.read_selection import read_id_keys as _row_keys, base_read_id as _base_rid
        if exact_read_ids:
            _match_read_id = lambda _r: bool(_row_keys(_r) & read_id_set)  # noqa: E731
            select_id_set = read_id_set
        else:
            raw_id_aliases = {
                _base_rid(str(_rid)) for _rid in read_id_set
                if not str(_rid).startswith(("alignment-record:", "lift-cohort:v1 ", "lift-record:v1 "))
            }
            _match_read_id = lambda _r: any(  # noqa: E731
                k in read_id_set or k in raw_id_aliases or _base_rid(k) in read_id_set
                for k in _row_keys(_r)
            )
            select_id_set = read_id_set | raw_id_aliases
    else:
        select_id_set = None
        _match_read_id = None
    quality_filters = list(
        active_quality_filters(state)
        if quality_filters is None
        else quality_filters
    )
    active_filter_groups = conjunctive_filter_groups.get()
    compiled_filter_groups = None
    if active_filter_groups:
        from services.read_selection import compile_filter_groups, read_matches_compiled_groups
        compiled_filter_groups = compile_filter_groups(active_filter_groups)
    active_excluded = excluded_read_ids.get()
    active_structured = structured_read_scope.get()
    early_read_id_filter = (
        read_id_set is not None
        and not quality_filters
        and not active_filter_groups
        and not active_excluded
        and not active_structured
    )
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
        candidates = select_read_ids(all_reads, select_id_set, aliases=not exact_read_ids)
    geom_filter = geometry_filter(layer_key)
    preserve_columns = not is_lifted(dataset)
    bc_include_layer_qualities = (
        bool(broad_cache_key[6]) if (broad_cache_key is not None and len(broad_cache_key) > 8) else True
    )
    exact_passthrough = (
        exact_view
        and broad_cache_key is not None
        and preserve_columns
        and getattr(dataset, "data_type", None) == "bam"
        and not getattr(dataset, "derived_layers", None)
        and not str(broad_cache_key[1]).startswith("meta:")
        and not isinstance(all_reads, PackedReads)
        and not isinstance(viewport_reads, PackedReadBuilder)
        and not quality_filters
        and overlay is None
        and row_filter is None
        and read_ids is None
        and conjunctive_filter_groups.get() is None
        and excluded_read_ids.get() is None
        and structured_read_scope.get() is None
        and pre_qf_spanning_sink.get() is None
        and (broad_cache_key[4] if len(broad_cache_key) > 4 else True) == bool(include_methylation)
        and broad_cache_layer_key(broad_cache_key) == layer_key
        and (bc_include_layer_qualities or not include_layer_qualities)
    )
    if exact_passthrough:
        ilq = bool(include_layer_qualities)
        for idx_r, read in enumerate(candidates):
            if not idx_r & 255:
                checkpoint()
            fast_read = _exact_view_passthrough_read(read, start, end, include_layer_qualities=ilq)
            if fast_read is not None:
                total_overlapping += 1
                if not spanning:
                    viewport_reads.append(fast_read)
                continue
            adjusted_read, is_spanning = project_broad_read_to_viewport(
                read,
                viewport_offset=viewport_offset,
                region_width=region_width,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=include_layer_qualities,
                index_intervals=index_intervals,
                geom_filter=geom_filter,
                preserve_columns=preserve_columns,
                elide_duplicate_nuc=False,
            )
            if adjusted_read is None:
                continue
            total_overlapping += 1
            if is_spanning:
                total_spanning += 1
            if not spanning or is_spanning:
                viewport_reads.append(adjusted_read)
        return viewport_reads, total_overlapping, total_spanning
    for read in candidates:
        if row_filter is not None and not row_filter(read):
            continue
        if early_read_id_filter:
            bounds = _read_viewport_bounds(read, viewport_offset, region_width, layer_key, geom_filter=geom_filter)
            if bounds is None:
                continue
            _read_start, _read_end, is_spanning = bounds
            total_overlapping += 1
            if is_spanning:
                total_spanning += 1
            if spanning and not is_spanning:
                continue
            if not _match_read_id(read):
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
                geom_filter=geom_filter,
                preserve_columns=preserve_columns,
                elide_duplicate_nuc=False,
            )
            if adjusted_read is not None and methylation_reparse_out is not None and include_methylation:
                lost_mod = bool(read.get("methyl_m6a") or read.get("methyl_m5c")) and not (
                    adjusted_read.get("methyl_m6a") or adjusted_read.get("methyl_m5c")
                )
                lost_deam = bool(read.get("deam")) and not adjusted_read.get("deam")
                if lost_deam or (lost_mod and not adjusted_read.get("deam")):
                    methylation_reparse_out.append(True)
                    return [], 0, 0
            if adjusted_read is not None and overlay is not None:
                adjusted_read = overlay(adjusted_read)
            if adjusted_read is not None and (not min_footprints or not adjusted_read.get("live_lift") or count_footprints(adjusted_read) >= min_footprints):
                span_sink = pre_qf_spanning_sink.get()
                if span_sink is not None:
                    span_sink[_span_row_identity(adjusted_read)] = bool(is_spanning)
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
            geom_filter=geom_filter,
            preserve_columns=preserve_columns,
            elide_duplicate_nuc=False,
        )
        if adjusted_read is None:
            continue
        if methylation_reparse_out is not None and include_methylation:
            lost_mod = bool(read.get("methyl_m6a") or read.get("methyl_m5c")) and not (
                adjusted_read.get("methyl_m6a") or adjusted_read.get("methyl_m5c")
            )
            lost_deam = bool(read.get("deam")) and not adjusted_read.get("deam")
            if lost_deam or (lost_mod and not adjusted_read.get("deam")):
                methylation_reparse_out.append(True)
                return [], 0, 0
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
        if active_excluded and read_matches_id_filter(adjusted_read, active_excluded):
            continue
        if compiled_filter_groups and not read_matches_compiled_groups(adjusted_read, compiled_filter_groups):
            continue
        total_overlapping += 1
        if is_spanning:
            total_spanning += 1
        if spanning and not is_spanning:
            continue

        if _match_read_id is None or _match_read_id(adjusted_read):
            span_sink = pre_qf_spanning_sink.get()
            if span_sink is not None:
                span_sink[_span_row_identity(adjusted_read)] = bool(is_spanning)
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
    sv_hidden: Iterable[str] = (),
    elide_duplicate_nuc: bool = True,
    min_broad_multiplier: int = 1,
) -> tuple[WorkingSet, int]:
    """Build a display-sampled working set without projecting every candidate read.

    A deep BAM view keeps a stable sample of its reads (services/read_sampling.py),
    unless ``full_working_set``; the working set then carries ``sampling``
    (kept and total counts) for the panel to say so.

    ``sv_min_len``: also summarise the SV events of every candidate read (not
    only the sampled ones) as the working set's ``sv_summary``; ``sv_hidden``: read names the summary leaves out (Hide
    read, matched on every identity of a row as the read track does), before sampling (merge audit 63 Codex 32 r3 #2).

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

    orig_hide_uncalled = hide_uncalled
    orig_quality_filters = list(
        active_quality_filters(state)
        if quality_filters is None
        else quality_filters
    )
    base_layer_key = make_layer_key(include_layers, requested_layers)
    base_include_layer_qualities = bool(include_layer_qualities)
    include_methylation = bool(include_methylation)
    region_width = end - start
    now = time.time()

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
                requested_layers=requested_layers, include_layer_qualities=base_include_layer_qualities,
                quality_filters=orig_quality_filters, infer_legacy_layers=infer_legacy_layers,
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
    hide_uncalled = effective_hide_uncalled(dataset, orig_hide_uncalled)

    layer_key = base_layer_key
    quality_filters = list(orig_quality_filters)
    include_layer_qualities = base_include_layer_qualities
    if quality_filters:
        layer_key = layer_key_for_quality_filters(layer_key, quality_filters, expand_wildcard=False)
        include_layer_qualities = True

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

    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.read_sampling import bounded_prefetch, sample_level as _display_sample_level
    from services.sv_molecules import MoleculeBudgetError

    low_memory = getattr(state, 'performance', {}).get('effective') == 'low'
    terminal_bp = short_terminal_footprint_bp_for(state)
    all_reads = None
    broad_cache_key = None
    broad_start = start
    broad_end = end
    level = 0
    phase_t0 = time.perf_counter()

    for _attempt in range(2):
        # Capture generation BEFORE looking up dataset and recomputing dataset-dependent
        # filters/capabilities so a replacement mid-load retries with the new dataset's policy.
        generation = dataset_generation(state, dataset_id)
        dataset = state.get_dataset(dataset_id)
        if not dataset:
            return WorkingSet([], 0, 0, chrom, start, end), 0
        if is_lifted(dataset):
            from services.lift.cohort import using_lift_cohort
            from services.read_metrics import sample_by_coverage, sample_stable_by_id
            with using_lift_cohort("display"):
                ws = build_working_set(state, dataset_id, chrom, start, end, spanning=spanning,
                    min_footprints=min_footprints, include_methylation=include_methylation, include_layers=include_layers,
                    requested_layers=requested_layers, include_layer_qualities=base_include_layer_qualities,
                    quality_filters=orig_quality_filters, infer_legacy_layers=infer_legacy_layers,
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
        hide_uncalled = effective_hide_uncalled(dataset, orig_hide_uncalled)
        layer_key = base_layer_key
        quality_filters = list(orig_quality_filters)
        include_layer_qualities = base_include_layer_qualities
        if quality_filters:
            layer_key = layer_key_for_quality_filters(layer_key, quality_filters, expand_wildcard=False)
            include_layer_qualities = True
        epoch = layer_epoch(state, dataset_id, layer_key)

        broad_multiplier = configured_prefetch_multiplier(state)
        from services.read_stream import is_prefetch
        if not is_prefetch() and not low_memory:
            if full_working_set:
                # An explicit full-cohort load must leave room for immediate navigation.
                # Keep one viewport on either side, as before visible-first sampling.
                broad_multiplier = max(3, broad_multiplier)
            elif min_broad_multiplier > 1:
                broad_multiplier = max(int(min_broad_multiplier), broad_multiplier)
        if getattr(dataset, "data_type", None) == "bigbed" and not effective_min_footprints:
            # Companion files multiply the cost of decoding a widened window.
            # Keep nearby pans cached without making first paint wait for 10 views.
            broad_multiplier = min(broad_multiplier, 2)
        broad_width = region_width * broad_multiplier
        broad_start = max(0, start - (broad_width - region_width) // 2)
        broad_end = broad_start + broad_width

        # A deep view: a stable sample of its reads, unless every read was asked for.
        level = 0 if full_working_set and not low_memory else _display_sample_level(state, dataset, chrom, start, end)
        if level:
            # A read gone to by name must be shown: outside the sample, load every read.
            from services.read_pins import current_pins
            from services.read_sampling import keeps
            pins_here = current_pins()
            # Opaque qualified pins (alignment-record:...) cannot be matched against raw BAM QNAMEs
            # before decoding, so disable sampling in Low memory too when qualified pins exist (Round 28 M7).
            if any(str(pin).startswith("alignment-record:") for pin in pins_here):
                level = 0
            # A pin may name a segment ("name_1"): its record's name is either form.
            elif not low_memory and any(not (keeps(pin, level) and keeps(re.sub(r"_\d+$", "", pin), level)) for pin in pins_here):
                level = 0
        # A deep BAM: no more prefetch around the view than its reads afford.
        if getattr(dataset, "data_type", None) == "bam":
            bounded = bounded_prefetch(state, dataset, chrom, start, end, broad_multiplier, level)
            if bounded != broad_multiplier:
                broad_multiplier = bounded
                broad_width = region_width * broad_multiplier
                broad_start = max(0, start - (broad_width - region_width) // 2)
                broad_end = broad_start + broad_width

        if dataset_generation(state, dataset_id) != generation or state.get_dataset(dataset_id) is not dataset:
            continue

        load_token = read_load_token(state, chrom, terminal_bp, sample_level=level)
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

        if all_reads is not None:
            if timings is not None:
                timings['broad_cache_hit'] = 1.0
        if all_reads is None:
            try:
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
                    expected_generation=generation,
                    expected_epoch=epoch,
                    expected_load_token=load_token,
                )
            except MoleculeBudgetError:
                if broad_start >= start and broad_end <= end:
                    raise
                broad_start, broad_end, broad_width = start, end, region_width
                all_reads, broad_cache_key = _load_and_cache_broad_reads_singleflight(
                    state,
                    dataset=dataset,
                    dataset_id=dataset_id,
                    chrom=chrom,
                    viewport_start=start,
                    viewport_end=end,
                    broad_start=start,
                    broad_end=end,
                    broad_width=region_width,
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
                    expected_generation=generation,
                    expected_epoch=epoch,
                    expected_load_token=load_token,
                )
        if all_reads is None or dataset_generation(state, dataset_id) != generation or state.get_dataset(dataset_id) is not dataset:
            all_reads = None
            broad_cache_key = None
            continue
        break
    else:
        return WorkingSet([], 0, 0, chrom, start, end), 0
    if timings is not None:
        timings['display_load_ms'] = (time.perf_counter() - phase_t0) * 1000

    bc_start = broad_cache_key[2] if broad_cache_key else broad_start
    bc_end = broad_cache_key[3] if broad_cache_key else broad_end
    viewport_offset = start - bc_start
    # Rescue split molecules whose anchor fell outside [start, end) inside a widened broad fetch
    # while a supplementary alignment overlaps [start, end).
    affected_qnames, affected_owners = _offscreen_primary_split_qnames(
        all_reads, start, end, bc_start, bc_end,
    )
    rescued_raw = _load_split_rescue_reads(
        affected_qnames=affected_qnames,
        dataset=dataset,
        dataset_id=dataset_id,
        chrom=chrom,
        start=start,
        end=end,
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
    ) if affected_qnames else []
    total_overlapping = 0
    total_spanning = 0
    working_count = 0
    candidates: list[tuple[float, int, dict, bool]] = []
    rescued_indices: set[int] = set()
    seen_candidate_keys: set[tuple] = set()

    phase_t0 = time.perf_counter()
    geom_filter = geometry_filter(layer_key)
    display_index = getattr(all_reads, '_display_index', None)
    exact_view = bc_start == start and bc_end == end
    if display_index is not None:
        overlapping = display_index.overlapping(viewport_offset, viewport_offset + region_width,
                                                include=geom_filter)
    elif exact_view and not isinstance(all_reads, PackedReads):
        overlapping = ((idx, read, 0, 0) for idx, read in enumerate(all_reads))
    else:
        overlapping = iter_broad_read_overlaps(state, all_reads, viewport_offset, viewport_offset + region_width)
    for idx, read, abs_read_start, abs_read_end in overlapping:
        if affected_owners and idx in affected_owners:
            continue
        if display_index is not None:
            lo, hi = abs_read_start - viewport_offset, abs_read_end - viewport_offset
            bounds = (lo, hi, lo <= 0 and hi >= region_width)
        else:
            bounds = _read_viewport_bounds(read, viewport_offset, region_width, layer_key, geom_filter=geom_filter)
        if bounds is None:
            continue
        read_start, read_end, is_spanning = bounds
        row_key = _row_match_key(read) if isinstance(read, dict) else None
        if row_key is not None:
            seen_candidate_keys.add(row_key)
        total_overlapping += 1
        if is_spanning:
            total_spanning += 1
        if spanning and not is_spanning:
            continue
        working_count += 1
        coverage = _candidate_coverage_from_bounds(read_start, read_end, region_width)
        candidates.append((coverage, idx, read, is_spanning))
    if rescued_raw:
        base_idx = len(all_reads)
        for r_off, read in enumerate(rescued_raw):
            row_key = _row_match_key(read) if isinstance(read, dict) else None
            if row_key is not None and row_key in seen_candidate_keys:
                continue
            bounds = _read_viewport_bounds(read, 0, region_width, layer_key)
            if bounds is None:
                continue
            if row_key is not None:
                seen_candidate_keys.add(row_key)
            read_start, read_end, is_spanning = bounds
            total_overlapping += 1
            if is_spanning:
                total_spanning += 1
            if spanning and not is_spanning:
                continue
            working_count += 1
            coverage = _candidate_coverage_from_bounds(read_start, read_end, region_width)
            r_idx = base_idx + r_off
            rescued_indices.add(r_idx)
            candidates.append((coverage, r_idx, read, is_spanning))
    if timings is not None:
        timings["display_candidate_ms"] = (time.perf_counter() - phase_t0) * 1000
    sv_summary = None
    if sv_min_len is not None:
        from services.sv_events import sv_summary_for_reads
        phase_t0 = time.perf_counter()
        summary_candidates = [read for _coverage, _idx, read, _is_spanning in candidates]
        if sv_hidden:
            from services.state_rules_runtime import _row_hidden
            hidden_set = frozenset(sv_hidden)
            summary_candidates = [read for read in summary_candidates if not _row_hidden(read, hidden_set)]
        sv_summary = sv_summary_for_reads(
            summary_candidates,
            start, end, int(sv_min_len), scope="loaded", chrom=chrom, conflict_options=sv_conflict_options)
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
        need_hydrate = [
            item[1] for item in selected + (profile_candidates or [])
            if item[1] not in rescued_indices
        ]
        hydrated = all_reads.take(need_hydrate) if need_hydrate else {}
        selected = [
            (coverage, idx, read if idx in rescued_indices else hydrated[idx], spans)
            for coverage, idx, read, spans in selected
        ]
        if profile_candidates is not None:
            profile_candidates = [
                (coverage, idx, read if idx in rescued_indices else hydrated[idx], spans)
                for coverage, idx, read, spans in profile_candidates
            ]
        if timings is not None:
            timings['display_expand_ms'] = (time.perf_counter() - phase_t0) * 1000
    elif broad_cache_key is not None and isinstance(all_reads, list) and len(all_reads) >= 4096:
        # Remember displayed/profile indices while raw so background compaction into PackedReads
        # seeds _selected directly (preserving warm-cache parity for follow-up scan/preview/pans).
        hot_ids = []
        if profile_candidates is not None:
            hot_ids.extend(item[1] for item in profile_candidates)
        hot_ids.extend(item[1] for item in selected)
        if hot_ids:
            cache_lock, _ = _broad_cache_sync(state)
            with cache_lock:
                hot_map = getattr(state, "_broad_hot_indices", None)
                if not isinstance(hot_map, dict):
                    hot_map = {}
                    state._broad_hot_indices = hot_map
                if len(hot_map) >= 64:
                    hot_map.pop(next(iter(hot_map)), None)
                hot_map[broad_cache_key] = hot_ids
    # Profile cap 0 means every eligible read, not no profile.
    if profile_layers:
        phase_t0 = time.perf_counter()
        has_rescued_profile = bool(
            rescued_indices and viewport_offset != 0
            and any(_idx in rescued_indices for _c, _idx, _r, _s in profile_candidates)
        )
        if has_rescued_profile:
            profile_reads = []
            for _coverage, _idx, read, _is_spanning in profile_candidates:
                row_offset = 0 if _idx in rescued_indices else viewport_offset
                proj_read, _ = project_broad_read_to_viewport(
                    read,
                    viewport_offset=row_offset,
                    region_width=region_width,
                    include_methylation=include_methylation,
                    layer_key=layer_key,
                    include_layer_qualities=include_layer_qualities,
                    index_intervals=(display_index is None) or (_idx in rescued_indices),
                    elide_duplicate_nuc=False,
                )
                if proj_read is not None:
                    profile_reads.append(proj_read)
            profile_coord_offset = 0
        else:
            profile_reads = [read for _coverage, _idx, read, _is_spanning in profile_candidates]
            profile_coord_offset = viewport_offset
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
            coordinate_offset=profile_coord_offset,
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
    reparse_slots: list[tuple[int, str, tuple, Optional[tuple]]] = []
    check_reparse_methyl = bool(
        include_methylation
        and getattr(dataset, "data_type", None) == "bam"
        and (bc_start < start or (bc_end is not None and bc_end > end))
    )
    phase_t0 = time.perf_counter()
    bc_ilq = (
        bool(broad_cache_key[6]) if (broad_cache_key is not None and len(broad_cache_key) > 8) else True
    )
    can_passthrough = (
        exact_view
        and not check_reparse_methyl
        and elide_duplicate_nuc
        and broad_cache_key is not None
        and getattr(dataset, "data_type", None) == "bam"
        and not getattr(dataset, "derived_layers", None)
        and not str(broad_cache_key[1]).startswith("meta:")
        and not quality_filters
        and scan_overlay is None
        and (broad_cache_key[4] if len(broad_cache_key) > 4 else True) == bool(include_methylation)
        and broad_cache_layer_key(broad_cache_key) == layer_key
        and (bc_ilq or not include_layer_qualities)
    )
    proj_index_intervals = not exact_view and display_index is None
    ilq = bool(include_layer_qualities)
    for idx_sel, (_coverage, _idx, read, is_spanning) in enumerate(selected):
        is_rescued = _idx in rescued_indices
        row_offset = 0 if is_rescued else viewport_offset
        if can_passthrough and not is_rescued:
            if not idx_sel & 255:
                checkpoint()
            fast_read = _exact_view_passthrough_read(read, start, end, include_layer_qualities=ilq)
            if fast_read is not None:
                viewport_reads.append(fast_read)
                continue
        adjusted_read, _ = project_broad_read_to_viewport(
            read,
            viewport_offset=row_offset,
            region_width=region_width,
            include_methylation=include_methylation,
            layer_key=layer_key,
            include_layer_qualities=include_layer_qualities,
            index_intervals=proj_index_intervals or is_rescued,
            geom_filter=geom_filter,
            preserve_columns=True,
            elide_duplicate_nuc=elide_duplicate_nuc,
        )
        if adjusted_read is None:
            continue
        needs_reparse = False
        if check_reparse_methyl and not is_rescued:
            lost_mod = bool(read.get("methyl_m6a") or read.get("methyl_m5c")) and not (
                adjusted_read.get("methyl_m6a") or adjusted_read.get("methyl_m5c")
            )
            lost_deam = bool(read.get("deam")) and not adjusted_read.get("deam")
            if lost_deam or (lost_mod and not adjusted_read.get("deam")):
                needs_reparse = True
        if scan_overlay is not None:
            adjusted_read = scan_overlay(adjusted_read)
        if quality_filters:
            adjusted_read = apply_quality_filters(adjusted_read, quality_filters)
            if adjusted_read is None:
                continue
        if needs_reparse:
            rid_str = str(adjusted_read.get("id", ""))
            if rid_str:
                reparse_slots.append((
                    len(viewport_reads),
                    rid_str,
                    _row_match_key(adjusted_read),
                    _row_match_key_without_occ(adjusted_read),
                ))
        viewport_reads.append(adjusted_read)
    if reparse_slots:
        # Cropping lost all modification/deamination marks on a BAM read whose exact
        # [start, end) fetch may trigger IUPAC/mismatch fallbacks; reload only those IDs
        # and match strictly by analysis_id / (library_id, id, record_sha256, occurrence)
        # so multi-library datasets sharing a QNAME are never conflated.
        from services.read_sampling import decode_read_scope
        reparse_ids = frozenset(rid for _pos, rid, _k, _k_no_occ in reparse_slots)
        scope_token = (
            decode_read_scope.set(dict(only_ids=reparse_ids, raw_aliases=reparse_ids))
            if decode_read_scope.get() is None
            else None
        )
        try:
            exact_rows = _load_broad_reads(
                dataset=dataset,
                dataset_id=dataset_id,
                chrom=chrom,
                broad_start=start,
                broad_end=end,
                broad_width=region_width,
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
        finally:
            if scope_token is not None:
                decode_read_scope.reset(scope_token)
        by_exact_key: dict[tuple, dict] = {}
        by_lib_key: dict[tuple, list[dict]] = {}
        for row in exact_rows:
            rid_str = str(row.get("id", ""))
            if rid_str not in reparse_ids:
                continue
            rk = _row_match_key(row)
            if rk is not None:
                by_exact_key.setdefault(rk, row)
            rk_no_occ = _row_match_key_without_occ(row)
            if rk_no_occ is not None:
                by_lib_key.setdefault(rk_no_occ, []).append(row)
        for slot_idx, _rid_str, rk, rk_no_occ in reparse_slots:
            exact_row = by_exact_key.get(rk) if rk is not None else None
            if exact_row is None and rk_no_occ is not None:
                bucket = by_lib_key.get(rk_no_occ) or []
                if len(bucket) == 1:
                    exact_row = bucket[0]
            if exact_row is None:
                continue
            proj_exact, _ = project_broad_read_to_viewport(
                exact_row,
                viewport_offset=0,
                region_width=region_width,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=include_layer_qualities,
                index_intervals=True,
                elide_duplicate_nuc=elide_duplicate_nuc,
            )
            if proj_exact is None:
                continue
            if scan_overlay is not None:
                proj_exact = scan_overlay(proj_exact)
            if quality_filters:
                proj_exact = apply_quality_filters(proj_exact, quality_filters)
                if proj_exact is None:
                    continue
            viewport_reads[slot_idx] = proj_exact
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


def _offscreen_primary_split_qnames(
    all_reads,
    start: int,
    end: int,
    bc_start: int,
    bc_end: Optional[int],
) -> tuple[set[str], set[int]]:
    """Find split molecules whose chosen anchor is offscreen while a supplementary overlaps ``[start, end)``.

    A widened broad fetch can include an offscreen primary (or higher-MAPQ
    supplementary) that ``molecule_alignments`` selects as the display anchor,
    hiding a supplementary alignment that a cold ``[start, end)`` fetch would
    have drawn. Returns ``(affected_qnames, affected_owner_indices)``.
    """
    if bc_start >= start and (bc_end is None or bc_end <= end):
        return set(), set()

    def _row_affected(row: dict) -> bool:
        sv_alns = row.get("sv_alignments") or ()
        if len(sv_alns) <= 1:
            return False
        rs, re_ = row.get("reference_start"), row.get("reference_end")
        if isinstance(rs, int) and isinstance(re_, int) and rs < end and re_ > start:
            return False
        has_inview_supp = False
        for aln in sv_alns:
            as_, ae_ = aln.get("reference_start"), aln.get("reference_end")
            if not (isinstance(as_, int) and isinstance(ae_, int) and as_ < end and ae_ > start):
                continue
            if not aln.get("supplementary"):
                # Another primary alignment of the same molecule overlaps [start, end)
                # and already has its own row in all_reads.
                return False
            has_inview_supp = True
        return has_inview_supp

    affected_qnames: set[str] = set()
    affected_owners: set[int] = set()
    display_index = getattr(all_reads, "_display_index", None)
    if display_index is not None:
        off = getattr(display_index, "split_off_anchor", None)
        if off is None or len(off) == 0:
            return affected_qnames, affected_owners
        import numpy as np
        hit_mask = (off[:, 1] < end) & (off[:, 2] > start)
        if not bool(np.any(hit_mask)):
            return affected_qnames, affected_owners
        metadata = display_index.metadata
        for owner_idx in np.unique(off[hit_mask, 0]).tolist():
            meta = metadata[int(owner_idx)]
            if _row_affected(meta):
                rid = meta.get("id")
                if rid:
                    affected_qnames.add(str(rid))
                    affected_owners.add(int(owner_idx))
        return affected_qnames, affected_owners

    for idx, read in enumerate(all_reads):
        if _row_affected(read):
            rid = read.get("id")
            if rid:
                affected_qnames.add(str(rid))
                affected_owners.add(idx)
    return affected_qnames, affected_owners


def _load_split_rescue_reads(
    *,
    affected_qnames: set[str],
    dataset,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    include_methylation: bool,
    layer_key: LayerKey,
    include_layer_qualities: bool,
    build_bam_reads: Callable,
    build_bigbed_reads: Callable,
    load_bigbed_marks: Callable,
    infer_legacy_layers: bool,
    legacy_nuc_min_size: int,
    min_footprints: int,
    short_terminal_footprint_bp: Optional[int],
    sample_level: int,
    hide_uncalled: bool,
) -> list[dict]:
    """Decode only the offscreen-primary split molecules at exact ``[start, end)``."""
    from services.read_sampling import decode_read_scope
    if not affected_qnames or getattr(dataset, "data_type", None) != "bam" or decode_read_scope.get() is not None:
        return []
    # Match exact original QNAMEs only (never strip numeric suffixes, which can admit
    # unrelated hash-excluded molecules like r_9 when rescuing r_4).
    exact_ids = frozenset(affected_qnames)
    token = decode_read_scope.set(dict(only_ids=exact_ids, raw_aliases=exact_ids))
    try:
        loaded = _load_broad_reads(
            dataset=dataset,
            dataset_id=dataset_id,
            chrom=chrom,
            broad_start=start,
            broad_end=end,
            broad_width=end - start,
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
    finally:
        decode_read_scope.reset(token)
    return [r for r in loaded if str(r.get("id", "")) in exact_ids]


def _existing_overlap_keys(state, all_reads, viewport_offset: int, region_width: int, layer_key) -> set:
    """Identity keys of every row in ``all_reads`` that overlaps the viewport (spanning or not)."""
    keys = set()
    for _idx, read, _lo, _hi in iter_broad_read_overlaps(
        state, all_reads, viewport_offset, viewport_offset + region_width,
    ):
        if _read_viewport_bounds(read, viewport_offset, region_width, layer_key) is not None:
            keys.add(_row_match_key(read) or ("id", str(read.get("id", ""))))
    return keys


def _dedup_rescued_raw(rescued_raw: list[dict], existing_keys: set) -> list[dict]:
    """Drop rescued records already present in ``existing_keys`` (or duplicated within rescue)."""
    seen = set(existing_keys)
    out = []
    for r in rescued_raw:
        rk = _row_match_key(r) or ("id", str(r.get("id", "")))
        if rk in seen:
            continue
        seen.add(rk)
        out.append(r)
    return out


def _row_match_key(row: dict) -> Optional[tuple]:
    """Library- and record-preserving identity key for deduplicating rescued/reparsed rows."""
    aid = row.get("analysis_id")
    if aid:
        return ("aid", str(aid))
    rid = str(row.get("id", ""))
    if not rid:
        return None
    return (
        "rec",
        row.get("library_id"),
        rid,
        row.get("record_sha256"),
        row.get("alignment_occurrence"),
    )


def _row_match_key_without_occ(row: dict) -> Optional[tuple]:
    aid = row.get("analysis_id")
    if aid:
        return ("aid", str(aid))
    rid = str(row.get("id", ""))
    if not rid:
        return None
    return (
        "rec_no_occ",
        row.get("library_id"),
        rid,
        row.get("record_sha256"),
    )


refill_fitted_ids: ContextVar[tuple[str, ...]] = ContextVar("refill_fitted_ids", default=())


def _raw_qnames_for_preserve(ids: Iterable[str]) -> set[str]:
    """Extract raw BAM QNAMEs (and stripped segment bases) from raw or qualified read IDs for Sampler keep_ids."""
    out: set[str] = set()
    if not ids:
        return out
    import json as _json
    for raw in ids:
        s = str(raw)
        if not s:
            continue
        if s.startswith(("alignment-record:v1 ", "lift-cohort:v1 ", "lift-record:v1 ")):
            try:
                parts = _json.loads(s.split(" ", 1)[1])
                if isinstance(parts, list) and len(parts) >= 2 and parts[1]:
                    q = str(parts[1])
                    out.add(q)
                    out.add(re.sub(r"_\d+$", "", q))
                    continue
            except (ValueError, TypeError, IndexError):
                pass
        out.add(s)
        out.add(re.sub(r"_\d+$", "", s))
    return out


@contextmanager
def preserving_refill_fitted_ids(ids: Iterable[str]):
    """Preserve in-scope fitted cluster members (after user pins) when capping a refill working set."""
    norm = tuple(dict.fromkeys(str(x) for x in (ids or ()) if x))
    if not norm:
        yield
        return
    tok = refill_fitted_ids.set(norm)
    try:
        yield
    finally:
        refill_fitted_ids.reset(tok)


def cap_working_reads_preserving_pins(reads: list, cap: int, *, seed: str) -> list:
    """Cap ``reads`` to ``cap`` while reserving user pins first, then exact fitted members, then aliases."""
    if cap <= 0 or len(reads) <= cap:
        return reads
    from services.read_metrics import sample_stable_by_id
    from services.read_pins import compact_read_id, current_pins
    from services.read_selection import read_id_keys
    pins = set(current_pins())
    fitted = set(refill_fitted_ids.get() or ())
    if not pins and not fitted:
        return sample_stable_by_id(reads, cap, seed=seed)
    exact_pin_rows = []
    alias_pin_rows = []
    exact_fitted_rows = []
    alias_fitted_rows = []
    other_rows = []
    for row in reads:
        rid = str(compact_read_id(row))
        row_keys = read_id_keys(row)
        base_rid = re.sub(r"_\d+$", "", rid)
        if pins and (row_keys & pins):
            exact_pin_rows.append(row)
        elif base_rid in pins:
            alias_pin_rows.append(row)
        elif fitted and (row_keys & fitted):
            exact_fitted_rows.append(row)
        elif fitted and base_rid in fitted:
            alias_fitted_rows.append(row)
        else:
            other_rows.append(row)
    pinned_rows = exact_pin_rows + alias_pin_rows
    if not pinned_rows and not exact_fitted_rows and not alias_fitted_rows:
        return sample_stable_by_id(reads, cap, seed=seed)
    if len(pinned_rows) >= cap:
        return pinned_rows[:cap]
    out = list(pinned_rows)
    for tier in (exact_fitted_rows, alias_fitted_rows, other_rows):
        rem = cap - len(out)
        if rem <= 0:
            break
        if not tier:
            continue
        if len(tier) <= rem:
            out.extend(tier)
        else:
            out.extend(sample_stable_by_id(tier, rem, seed=seed))
    return out


def has_warm_unsampled_cache_entry(
    state,
    dataset,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    *,
    spanning: bool,
    min_footprints: int,
    hide_uncalled: bool,
    include_methylation: bool,
    layer_key: LayerKey,
    include_layer_qualities: bool,
    infer_legacy_layers: bool,
    legacy_nuc_min_size: int,
    quality_filters: list,
    sample_seed: str,
    terminal_bp: Optional[int],
    now: float,
    expand_wildcard: bool = True,
) -> bool:
    """Pure in-memory check for a warm unsampled working-set or broad-cache hit (0 BAM probes)."""
    from services.read_pins import current_pins
    eff_mf = int(min_footprints or 0) if dataset.available_layers.get("footprint", True) else 0
    probe_lk = layer_key
    probe_q = bool(include_layer_qualities)
    if quality_filters:
        probe_lk = layer_key_for_quality_filters(probe_lk, quality_filters, expand_wildcard=expand_wildcard)
        probe_q = True
    full_token = read_load_token(state, chrom, terminal_bp, sample_level=0)
    max_working = int(getattr(state, "max_working_reads", 0) or 0)
    pin_capped = bool(max_working > 0 and current_pins())
    # 1. Check exact unsampled _working_set_cache entry (survives _broad_cache eviction).
    # Skip unpinned cached working sets when active pins + max_working_reads require pin-preserving capping.
    if hasattr(state, "_working_set_cache") and not state.__dict__.get("scan_registry") and not pin_capped:
        ws_key = make_working_cache_key(
            dataset_id,
            chrom,
            start,
            end,
            spanning,
            eff_mf,
            max_working,
            include_methylation,
            probe_lk,
            quality_filters,
            sample_seed,
            infer_legacy_layers,
            legacy_nuc_min_size,
            probe_q,
            topology=full_token,
            hide_uncalled=hide_uncalled,
        )
        cache_lock, _ = _broad_cache_sync(state)
        timeout = getattr(state, "_working_set_cache_timeout", None)
        with cache_lock:
            entry = state._working_set_cache.get(ws_key)
            if entry is not None:
                _ws, ts = entry
                if timeout is None or now - ts <= timeout:
                    return True
    # 2. Check covering unsampled _broad_cache entry.
    full_hit, _ = find_broad_cache_entry(
        state,
        dataset_id,
        chrom,
        start,
        end,
        include_methylation,
        probe_lk,
        now,
        include_layer_qualities=probe_q,
        infer_legacy_layers=infer_legacy_layers,
        legacy_nuc_min_size=legacy_nuc_min_size,
        min_footprints=eff_mf,
        load_token=full_token,
        hide_uncalled=hide_uncalled,
    )
    return full_hit is not None


def compact_all_broad_multiplier(
    state,
    dataset,
    chrom: str,
    start: int,
    end: int,
    effective_min_footprints: int = 0,
) -> float:
    """Bounded pan margin for full multi-dataset ``compact_all`` loads.

    Keeps neighboring windows cached after the initial full load (as
    ``build_sampled_display_working_set`` does for single-dataset
    ``full_working_set=True`` loads) while respecting low-memory mode,
    configured ``prefetch_multiplier``, and molecule collection budgets.
    """
    from services.background_work import is_speculative_read
    from services.read_stream import is_prefetch
    from services.sv_molecules import MOLECULE_MAX_GROUPS
    if dataset is None or is_prefetch() or is_speculative_read():
        return 1.0
    if getattr(state, "performance", {}).get("effective") == "low":
        return 1.0
    data_type = getattr(dataset, "data_type", None)
    if data_type not in ("bam", "bigbed"):
        return 1.0
    config = getattr(state, "config", None) or {}
    try:
        configured = int(config.get("prefetch_multiplier", DEFAULT_PREFETCH_MULTIPLIER))
    except (TypeError, ValueError, AttributeError):
        configured = DEFAULT_PREFETCH_MULTIPLIER
    if configured <= 1:
        return 1.0
    cap = float(configured)
    if data_type == "bigbed":
        return min(cap, 2.0 if not effective_min_footprints else 3.0)
    region_width = max(1, int(end) - int(start))
    from services.read_sampling import estimate_dataset_reads
    est_1x = estimate_dataset_reads(state, dataset, chrom, start, end)
    # Keep headroom below MOLECULE_MAX_GROUPS (250k per BAM fetch) so widening
    # cannot push a deep viewport into MoleculeBudgetError.
    group_limit = float(MOLECULE_MAX_GROUPS) * 0.72
    if est_1x is None:
        return min(cap, 3.0)
    if est_1x <= 15_000:
        max_mult = min(cap, 3.0)
        broad_w = max(region_width, int(round(region_width * max_mult)))
        lo = max(0, int(start) - (broad_w - region_width) // 2)
        est_w = estimate_dataset_reads(state, dataset, chrom, lo, lo + broad_w)
        if est_w is None or est_w <= group_limit:
            return max_mult
    budget = max(est_1x * 1.6, est_1x + 15_000.0)
    for mult in (3.0, 2.0, 1.5):
        if mult > cap:
            continue
        broad_w = max(region_width, int(round(region_width * mult)))
        lo = max(0, int(start) - (broad_w - region_width) // 2)
        est_m = estimate_dataset_reads(state, dataset, chrom, lo, lo + broad_w)
        if est_m is not None and est_m > group_limit and est_m > est_1x * 1.15:
            continue
        if mult == 1.5:
            return 1.5
        if est_m is None or est_m <= budget:
            return mult
    return 1.0


def try_compact_all_display_from_broad(
    state,
    dataset_id: str,
    chrom: str,
    start: int,
    end: int,
    *,
    spanning: bool,
    max_reads: int,
    downsample: Optional[int],
    coverage_sample: bool,
    sample_seed: str,
    min_footprints: int,
    hide_uncalled: Optional[bool],
    include_methylation: bool,
    include_layers: bool,
    requested_layers,
    include_layer_qualities: bool,
    infer_legacy_layers: bool,
    legacy_nuc_min_size: int,
    build_bam_reads: Callable,
    build_bigbed_reads: Callable,
    load_bigbed_marks: Callable,
    quality_filters: Optional[Iterable[dict]] = None,
    can_use_display_index: bool = True,
    timings: Optional[dict[str, float]] = None,
) -> tuple[Optional[dict], bool]:
    """Serve ``compact_all`` directly from caches without unpacking the whole cohort.

    Checks ``_working_set_cache`` before ``_broad_cache`` so an exact revisit never
    triggers a broad decode. On miss, populates ``_broad_cache`` with a bounded pan
    margin (retrying at exact 1x if ``MoleculeBudgetError`` is raised). If the loaded
    cohort cannot use the indexed fast path (e.g. < 4096 rows, ungrouped index, or
    nested primary intervals), builds and returns ``fallback_working_set`` from the
    already-loaded cohort instead of discarding it and decoding again.

    Returns ``(fast_payload_or_none, was_cache_hit)``.
    """
    import numpy as np
    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.read_pins import compact_read_id, with_pinned
    from services.read_response_payloads import sort_compact_reads_for_display
    from services.read_sampling import decode_read_scope
    from services.cluster_sample import cluster_sample_scope
    from services.lift.reads import display_sampling
    from services.sv_molecules import MoleculeBudgetError
    from services.read_endpoint import quality_filters_require_full_projection

    ensure_broad_cache_schema(state)
    q_filters = list(active_quality_filters(state) if quality_filters is None else quality_filters)
    if not can_use_display_index or quality_filters_require_full_projection(q_filters):
        return None, False
    target_count = downsample if (downsample is not None and downsample > 0) else max_reads
    if not target_count or target_count <= 0:
        return None, False
    if (getattr(state, "performance", {}).get("effective") == "low"
            or decode_read_scope.get() is not None
            or cluster_sample_scope.get() is not None):
        return None, False

    norm_seed = normalize_sample_seed(sample_seed)
    region_width = end - start
    max_working = int(getattr(state, "max_working_reads", 0) or 0)

    for _attempt in range(2):
        # Capture generation BEFORE looking up dataset so replacement during estimation
        # or loading can never publish an old dataset's rows under a new generation.
        generation = dataset_generation(state, dataset_id)
        dataset = state.get_dataset(dataset_id)
        if dataset is None or getattr(dataset, "data_type", None) not in ("bam", "bigbed"):
            return None, False
        if display_sampling(dataset):
            return None, False

        effective_min_footprints = (
            int(min_footprints or 0)
            if dataset.available_layers.get("footprint", True)
            else 0
        )
        hide_uncalled_eff = effective_hide_uncalled(dataset, hide_uncalled)
        layer_key = make_layer_key(include_layers, requested_layers)
        eff_include_qualities = bool(include_layer_qualities)
        if q_filters:
            layer_key = layer_key_for_quality_filters(
                layer_key, q_filters, expand_wildcard=not display_layers_only.get(),
            )
            eff_include_qualities = True
        now = time.time()
        epoch = layer_epoch(state, dataset_id, layer_key)
        terminal_bp = short_terminal_footprint_bp_for(state)
        topology = read_load_token(state, chrom, terminal_bp, sample_level=0)

        working_cache_key = make_working_cache_key(
            dataset_id,
            chrom,
            start,
            end,
            spanning,
            effective_min_footprints,
            max_working,
            include_methylation,
            layer_key,
            q_filters,
            norm_seed,
            infer_legacy_layers,
            legacy_nuc_min_size,
            eff_include_qualities,
            topology=topology,
            hide_uncalled=hide_uncalled_eff,
        )
        cache_lock, _inflight = _broad_cache_sync(state)
        with cache_lock:
            cached_ws_entry = state._working_set_cache.get(working_cache_key)
            if cached_ws_entry:
                cached_ws, ts = cached_ws_entry
                timeout = state._working_set_cache_timeout
                if timeout is None or now - ts <= timeout:
                    state._working_set_cache.move_to_end(working_cache_key)
                    return {"fallback_working_set": cached_ws}, True
                state._working_set_cache.pop(working_cache_key, None)

        all_reads, broad_cache_key = find_broad_cache_entry(
            state,
            dataset_id,
            chrom,
            start,
            end,
            include_methylation,
            layer_key,
            now,
            include_layer_qualities=eff_include_qualities,
            infer_legacy_layers=infer_legacy_layers,
            legacy_nuc_min_size=legacy_nuc_min_size,
            min_footprints=effective_min_footprints,
            load_token=topology,
            hide_uncalled=hide_uncalled_eff,
        )
        was_cache_hit = all_reads is not None
        if all_reads is None:
            broad_multiplier = compact_all_broad_multiplier(
                state, dataset, chrom, start, end, effective_min_footprints,
            )
            if dataset_generation(state, dataset_id) != generation or state.get_dataset(dataset_id) is not dataset:
                continue
            broad_width = max(region_width, int(round(region_width * broad_multiplier)))
            broad_start = max(0, start - (broad_width - region_width) // 2)
            broad_end = broad_start + broad_width
            chrom_len = state._chrom_size_for(chrom) if hasattr(state, "_chrom_size_for") else None
            if chrom_len:
                if broad_end > chrom_len:
                    broad_end = int(chrom_len)
                    broad_start = max(0, min(broad_start, broad_end - broad_width))
                if broad_start > start:
                    broad_start = max(0, start)
            load_t0 = time.perf_counter()
            try:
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
                    include_layer_qualities=eff_include_qualities,
                    build_bam_reads=build_bam_reads,
                    build_bigbed_reads=build_bigbed_reads,
                    load_bigbed_marks=load_bigbed_marks,
                    infer_legacy_layers=infer_legacy_layers,
                    legacy_nuc_min_size=legacy_nuc_min_size,
                    min_footprints=effective_min_footprints,
                    short_terminal_footprint_bp=terminal_bp,
                    sample_level=0,
                    hide_uncalled=hide_uncalled_eff,
                    expected_generation=generation,
                    expected_epoch=epoch,
                    expected_load_token=topology,
                )
            except MoleculeBudgetError:
                if broad_start >= start and broad_end <= end:
                    raise
                all_reads, broad_cache_key = _load_and_cache_broad_reads_singleflight(
                    state,
                    dataset=dataset,
                    dataset_id=dataset_id,
                    chrom=chrom,
                    viewport_start=start,
                    viewport_end=end,
                    broad_start=start,
                    broad_end=end,
                    broad_width=region_width,
                    include_methylation=include_methylation,
                    layer_key=layer_key,
                    include_layer_qualities=eff_include_qualities,
                    build_bam_reads=build_bam_reads,
                    build_bigbed_reads=build_bigbed_reads,
                    load_bigbed_marks=load_bigbed_marks,
                    infer_legacy_layers=infer_legacy_layers,
                    legacy_nuc_min_size=legacy_nuc_min_size,
                    min_footprints=effective_min_footprints,
                    short_terminal_footprint_bp=terminal_bp,
                    sample_level=0,
                    hide_uncalled=hide_uncalled_eff,
                    expected_generation=generation,
                    expected_epoch=epoch,
                    expected_load_token=topology,
                )
            if all_reads is None or dataset_generation(state, dataset_id) != generation:
                continue
            if timings is not None:
                timings["broad_load_ms"] = (time.perf_counter() - load_t0) * 1000
        break
    else:
        return None, False

    bc_start = broad_cache_key[2] if broad_cache_key else start
    bc_end = broad_cache_key[3] if broad_cache_key else end
    affected_qnames, affected_owners = _offscreen_primary_split_qnames(
        all_reads, start, end, bc_start, bc_end,
    )
    rescued_raw = _load_split_rescue_reads(
        affected_qnames=affected_qnames,
        dataset=dataset,
        dataset_id=dataset_id,
        chrom=chrom,
        start=start,
        end=end,
        include_methylation=include_methylation,
        layer_key=layer_key,
        include_layer_qualities=eff_include_qualities,
        build_bam_reads=build_bam_reads,
        build_bigbed_reads=build_bigbed_reads,
        load_bigbed_marks=load_bigbed_marks,
        infer_legacy_layers=infer_legacy_layers,
        legacy_nuc_min_size=legacy_nuc_min_size,
        min_footprints=effective_min_footprints,
        short_terminal_footprint_bp=terminal_bp,
        sample_level=0,
        hide_uncalled=hide_uncalled_eff,
    ) if affected_qnames else []

    display_index = getattr(all_reads, "_display_index", None)
    if (
        display_index is None
        or getattr(display_index, "group_names", None) is None
        or getattr(display_index, "has_nested_primary", False)
    ):
        # Never discard an already-loaded cohort: project it into a WorkingSet directly.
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
            read_ids=None,
            include_methylation=include_methylation,
            layer_key=layer_key,
            include_layer_qualities=eff_include_qualities,
            quality_filters=q_filters,
            bc_end=bc_end,
        )
        if rescued_raw:
            existing_keys = _existing_overlap_keys(state, all_reads, start - bc_start, region_width, layer_key)
            unique_rescued = _dedup_rescued_raw(rescued_raw, existing_keys)
            if unique_rescued:
                rescued_vp, r_ov, r_sp = _viewport_reads_from_broad(
                    state=state,
                    all_reads=unique_rescued,
                    dataset=dataset,
                    region_width=region_width,
                    bc_start=start,
                    start=start,
                    end=end,
                    spanning=spanning,
                    min_footprints=effective_min_footprints,
                    read_ids=None,
                    include_methylation=include_methylation,
                    layer_key=layer_key,
                    include_layer_qualities=eff_include_qualities,
                    quality_filters=q_filters,
                    bc_end=end,
                )
                if r_ov:
                    viewport_reads = list(viewport_reads) + list(rescued_vp)
                    total_overlapping += r_ov
                    total_spanning += r_sp
        ws = WorkingSet(viewport_reads, total_overlapping, total_spanning, chrom, start, end)
        _store_working_set(state, working_cache_key, ws, dataset_id, generation, layer_key, epoch)
        return {"fallback_working_set": ws}, was_cache_hit

    viewport_offset = start - bc_start
    phase_t0 = time.perf_counter()
    owners, vis_lo, vis_hi, prim_lo, prim_hi, has_primary = display_index.overlapping_bounds(
        viewport_offset, viewport_offset + region_width, include=geometry_filter(layer_key),
    )
    if affected_owners and len(owners):
        keep_mask = np.asarray([int(o) not in affected_owners for o in owners], dtype=bool)
        if not bool(np.all(keep_mask)):
            owners = owners[keep_mask]
            vis_lo = vis_lo[keep_mask]
            vis_hi = vis_hi[keep_mask]
            prim_lo = prim_lo[keep_mask]
            prim_hi = prim_hi[keep_mask]
            has_primary = has_primary[keep_mask]

    rescued_projected: list[dict] = []
    if rescued_raw:
        existing_keys = {
            _row_match_key(display_index.metadata[int(o)]) or ("id", str(display_index.metadata[int(o)].get("id", "")))
            for o in owners
        }
        r_vis_lo, r_vis_hi, r_prim_lo, r_prim_hi, r_has_prim = [], [], [], [], []
        for r_raw in rescued_raw:
            r_bounds = _read_viewport_bounds(r_raw, 0, region_width, layer_key)
            if r_bounds is None:
                continue
            r_proj, _r_sp = project_broad_read_to_viewport(
                r_raw,
                viewport_offset=0,
                region_width=region_width,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=eff_include_qualities,
                index_intervals=False,
                bounds=r_bounds,
                preserve_columns=True,
            )
            if r_proj is None:
                continue
            if q_filters and quality_filters_apply_to(r_proj):
                r_proj = apply_quality_filters(r_proj, q_filters)
                if r_proj is None:
                    continue
            rk = _row_match_key(r_proj) or ("id", str(r_proj.get("id", "")))
            if rk in existing_keys:
                continue
            existing_keys.add(rk)
            rescued_projected.append(r_proj)
            r_vis_lo.append(r_bounds[0] + viewport_offset)
            r_vis_hi.append(r_bounds[1] + viewport_offset)
            ivs = r_proj.get("intervals") or ()
            if ivs:
                r_prim_lo.append(int(ivs[0][0]) + viewport_offset)
                r_prim_hi.append(int(ivs[-1][1]) + viewport_offset)
                r_has_prim.append(True)
            else:
                r_prim_lo.append(0)
                r_prim_hi.append(0)
                r_has_prim.append(False)
        if rescued_projected:
            neg_owners = np.arange(-1, -1 - len(rescued_projected), -1, dtype=np.int64)
            owners = np.concatenate([owners, neg_owners])
            vis_lo = np.concatenate([vis_lo, np.asarray(r_vis_lo, dtype=np.int64)])
            vis_hi = np.concatenate([vis_hi, np.asarray(r_vis_hi, dtype=np.int64)])
            prim_lo = np.concatenate([prim_lo, np.asarray(r_prim_lo, dtype=np.int64)])
            prim_hi = np.concatenate([prim_hi, np.asarray(r_prim_hi, dtype=np.int64)])
            has_primary = np.concatenate([has_primary, np.asarray(r_has_prim, dtype=bool)])

    total_overlapping = int(len(owners))
    rel_vis_lo = vis_lo - viewport_offset
    rel_vis_hi = vis_hi - viewport_offset
    is_spanning_arr = (rel_vis_lo <= 0) & (rel_vis_hi >= region_width)
    total_spanning = int(np.count_nonzero(is_spanning_arr))

    if spanning and total_overlapping:
        owners = owners[is_spanning_arr]
        rel_vis_lo = rel_vis_lo[is_spanning_arr]
        rel_vis_hi = rel_vis_hi[is_spanning_arr]
        prim_lo = prim_lo[is_spanning_arr]
        prim_hi = prim_hi[is_spanning_arr]
        has_primary = has_primary[is_spanning_arr]
        is_spanning_arr = is_spanning_arr[is_spanning_arr]

    working_count = int(len(owners))
    metadata = display_index.metadata
    if working_count == 0:
        if timings is not None:
            timings["display_select_ms"] = (time.perf_counter() - phase_t0) * 1000
        return {
            "display_reads": [],
            "total_overlapping": total_overlapping,
            "total_spanning": total_spanning,
            "working_count": 0,
            "summary_reads": [],
            "broad_reads": all_reads,
            "layer_key": layer_key,
        }, was_cache_hit

    eff_rel_lo = np.where(has_primary, prim_lo - viewport_offset, rel_vis_lo)
    eff_rel_hi = np.where(has_primary, prim_hi - viewport_offset, rel_vis_hi)
    disp_starts = np.maximum(0, eff_rel_lo)
    disp_ends = np.minimum(region_width, eff_rel_hi)
    body_ovs = np.maximum(0, disp_ends - disp_starts)

    def _meta_for_pos(pos: int) -> dict:
        oid = int(owners[pos])
        return metadata[oid] if oid >= 0 else rescued_projected[-oid - 1]

    if working_count > target_count:
        if coverage_sample and not spanning:
            tie_rank = np.where(owners >= 0, owners, len(metadata) - owners)
            order = np.lexsort((tie_rank, disp_starts, -body_ovs))
            selected_pos = order[:target_count].tolist()
        else:
            from services.stable_sample import lowest_k, seed_int, stable_key
            s_int = seed_int(norm_seed)
            tie_rank = np.where(owners >= 0, owners, len(metadata) - owners)
            order = np.lexsort((tie_rank, disp_starts))
            selected_pos = lowest_k(
                order.tolist(),
                target_count,
                key=lambda pos: stable_key(s_int, dataset_id, str(compact_read_id(_meta_for_pos(pos)))),
                ident=lambda pos: str(compact_read_id(_meta_for_pos(pos))),
            )
        selected_pos = with_pinned(
            selected_pos,
            range(working_count),
            lambda pos: compact_read_id(_meta_for_pos(pos)),
        )
    else:
        selected_pos = list(range(working_count))

    if timings is not None:
        timings["display_select_ms"] = (time.perf_counter() - phase_t0) * 1000

    expand_t0 = time.perf_counter()
    selected_owner_indices = [int(owners[pos]) for pos in selected_pos if int(owners[pos]) >= 0]
    hydrated = all_reads.take(selected_owner_indices) if selected_owner_indices else {}
    display_reads = []
    for pos in selected_pos:
        row_idx = int(owners[pos])
        if row_idx < 0:
            display_reads.append(rescued_projected[-row_idx - 1])
            continue
        raw_read = hydrated[row_idx]
        bounds = (int(rel_vis_lo[pos]), int(rel_vis_hi[pos]), bool(is_spanning_arr[pos]))
        projected, _ = project_broad_read_to_viewport(
            raw_read,
            viewport_offset=viewport_offset,
            region_width=region_width,
            include_methylation=include_methylation,
            layer_key=layer_key,
            include_layer_qualities=eff_include_qualities,
            index_intervals=False,
            bounds=bounds,
            preserve_columns=True,
        )
        if projected is None:
            continue
        if q_filters and quality_filters_apply_to(projected):
            projected = apply_quality_filters(projected, q_filters)
            if projected is None:
                continue
        display_reads.append(projected)
    display_reads = sort_compact_reads_for_display(display_reads)
    if timings is not None:
        timings["display_expand_ms"] = (time.perf_counter() - expand_t0) * 1000

    # When every row in the packed cohort overlaps this view with no split rescue,
    # reuse the immutable metadata sequence directly so SV indexing caches across pans.
    if not rescued_projected and working_count == len(metadata):
        summary_reads = metadata
    else:
        summary_reads = [
            metadata[int(i)] if int(i) >= 0 else rescued_projected[-int(i) - 1]
            for i in owners
        ]
    return {
        "display_reads": display_reads,
        "total_overlapping": total_overlapping,
        "total_spanning": total_spanning,
        "working_count": working_count,
        "summary_reads": summary_reads,
        "broad_reads": all_reads,
        "layer_key": layer_key,
    }, was_cache_hit


class WorkingSetNotCached(Exception):
    """Raised under ``working_set_probe`` when building the working set would read the BAM."""


# Set while asking whether a view's working set can be built from the caches
# alone (services/first_paint.py): a build that would load reads raises
# ``WorkingSetNotCached`` instead.
working_set_probe: ContextVar[bool] = ContextVar("working_set_probe", default=False)
# Set by compact_all_dataset_result to observe whether _build_working_set served
# from _working_set_cache or _broad_cache without mutating cached WorkingSet objects.
working_set_cache_hit_sink: ContextVar[Optional[list]] = ContextVar("working_set_cache_hit_sink", default=None)
# Set while the read display builds a working set (named reads): a wildcard quality filter applies to the layers the
# view asked for and loads no others (layer_key_for_quality_filters expand_wildcard=False).
display_layers_only: ContextVar[bool] = ContextVar("display_layers_only", default=False)
# Optional map populated with id(adjusted_read) -> pre-quality-filter is_spanning by _viewport_reads_from_broad
# so named-row spanning caches preserve exact pre-quality spanning status without mutating read dicts.
pre_qf_spanning_sink: ContextVar[Optional[dict]] = ContextVar("pre_qf_spanning_sink", default=None)


def working_set_sample_level(state, dataset, chrom: str, start: int, end: int, *, read_ids=None) -> int:
    """Return the exact Low-memory / display sampling level ``_build_working_set`` uses for a query."""
    from services.read_pins import current_pins
    from services.read_sampling import sample_level, decode_read_scope
    from services.lift.reads import display_sampling
    from services.cluster_sample import cluster_sample_scope
    if cluster_sample_scope.get() is not None:
        return 1
    groups = conjunctive_filter_groups.get()
    structured = structured_read_scope.get()
    # Explicit read restrictions, conjunctive filter_groups, or structured union scopes without a
    # decode scope must never use a sampled broad cache or pre-decode hash sampling (Round 34 H2 / Round 36 M2).
    if (groups or structured or read_ids is not None) and decode_read_scope.get() is None:
        return 0
    unresolved_qualified = (
        _has_unresolved_qualified_ids(read_ids, dataset)
        or _has_unresolved_qualified_ids(refill_fitted_ids.get(), dataset)
        or any(str(pin).startswith("alignment-record:") for pin in current_pins())
    )
    if unresolved_qualified:
        return 0
    low_memory = getattr(state, 'performance', {}).get('effective') == 'low'
    if not (low_memory or display_sampling(dataset)):
        return 0
    if decode_read_scope.get() is not None:
        return 1
    if low_memory:
        # Target 2x the working-set cap (e.g. 4,000 raw pre-filter reads for a 2,000-read cap)
        # with floor(log2) so narrow high-depth loci land near max_working_reads (~1,500-2,000)
        # instead of 10x below it; cap_working_reads_preserving_pins enforces the exact cap.
        ws_cap = int(getattr(state, 'max_working_reads', 0) or 0)
        return sample_level(
            state, dataset, chrom, start, end,
            target_override=(2 * ws_cap) if ws_cap > 0 else None,
            floor_level=ws_cap > 0,
        )
    return sample_level(state, dataset, chrom, start, end)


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
    exact_read_ids: bool = False,
    allow_sampled_cache: bool = True,
    _generation_retry: bool = False,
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
                exact_read_ids=exact_read_ids,
                allow_sampled_cache=allow_sampled_cache,
            )
            shift = segment.logical_start - start
            merged_inputs.extend(shift_compact_read(read, shift, segment.logical_start - segment.ref_start)
                for read in segment_set.reads)

        viewport_reads = merge_compact_reads_by_id(merged_inputs)
        # Each segment overlaid its rows before its quality filters: their receipts name this view, so the
        # post-pass over it (BrowserState.build_working_set) never restores a filtered mark.
        from services.scan.overlay import rewindow_receipts
        viewport_reads = rewindow_receipts(viewport_reads, chrom, start, end)
        circ_excl = excluded_read_ids.get()
        if circ_excl:
            viewport_reads = [r for r in viewport_reads if not read_matches_id_filter(r, circ_excl)]
        circ_groups = conjunctive_filter_groups.get()
        if circ_groups:
            from services.read_selection import compile_filter_groups, read_matches_compiled_groups
            compiled_circ_groups = compile_filter_groups(circ_groups)
            viewport_reads = [
                r for r in viewport_reads
                if read_matches_compiled_groups(r, compiled_circ_groups)
            ]
        circ_strand = required_read_strand.get()
        if circ_strand and getattr(dataset, "data_type", None) != "bam_livelift":
            from services.read_strand import filter_reads_by_strand, strand_calls
            viewport_reads = filter_reads_by_strand(viewport_reads, circ_strand, strand_calls(state, dataset_id))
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
            viewport_reads = cap_working_reads_preserving_pins(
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
    from services.read_pins import current_pins
    active_filter_groups = conjunctive_filter_groups.get()
    compiled_filter_groups = None
    if active_filter_groups:
        from services.read_selection import compile_filter_groups, read_matches_compiled_groups
        compiled_filter_groups = compile_filter_groups(active_filter_groups)
    active_excluded = excluded_read_ids.get()
    active_structured = structured_read_scope.get()
    active_strand = required_read_strand.get()
    pin_capped_working = bool(int(getattr(state, "max_working_reads", 0) or 0) > 0 and (current_pins() or refill_fitted_ids.get()))
    # Never cache strand-prefiltered or structured-scope working sets under an unfiltered key (Round 32 H2 / Round 36 M2).
    cacheable = (
        read_ids is None
        and not pin_capped_working
        and not active_filter_groups
        and not active_excluded
        and not active_structured
        and not active_strand
    )
    epoch = layer_epoch(state, dataset_id, layer_key)
    from services.compact_read_loader import short_terminal_footprint_bp_for
    terminal_bp = short_terminal_footprint_bp_for(state)
    from services.read_sampling import sampling_info
    low_memory = getattr(state, 'performance', {}).get('effective') == 'low'
    from services.read_sampling import decode_read_scope
    from services.cluster_sample import cluster_sample_scope
    cluster_sample = cluster_sample_scope.get()
    level = working_set_sample_level(state, dataset, chrom, start, end, read_ids=read_ids)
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
    if read_ids is not None and not active_filter_groups and not active_excluded and not active_strand and _scoped_cacheable(state, dataset, read_ids, low_memory, cluster_sample):
        from services.scoped_read_analysis import selected_analysis
        from services.nuc.store import nuc_identity
        # (A selected analysis counts its totals over its own reads: its entries are its own.)
        from services.cluster_sample import assigned_cluster_scope
        scoped_key = working_cache_key + (('scoped-read-ids', _read_ids_digest(read_ids), bool(selected_analysis.get()),
                                           bool(assigned_cluster_scope.get()), bool(exact_read_ids), nuc_identity(dataset)),)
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
                    sink = working_set_cache_hit_sink.get()
                    if sink is not None:
                        sink.append(True)
                    span_sink = pre_qf_spanning_sink.get()
                    if span_sink is not None:
                        cached_spans = getattr(working_set, "_pre_qf_spans", None)
                        if cached_spans:
                            span_sink.update(cached_spans)
                    return working_set if cacheable else _own_reads(working_set)
                state._working_set_cache.pop(lookup_key, None)

    requested_prefetch_multiplier = broad_prefetch_multiplier
    if broad_prefetch_multiplier is None:
        broad_prefetch_multiplier = configured_prefetch_multiplier(state)
        use_bounded_prefetch = True
    else:
        use_bounded_prefetch = bool(level)
    broad_multiplier = max(1.0, float(broad_prefetch_multiplier or 1))
    if use_bounded_prefetch and getattr(dataset, "data_type", None) in ("bam", "bam_livelift"):
        from services.read_sampling import MIN_PREFETCH, bounded_prefetch
        if broad_multiplier > MIN_PREFETCH:
            broad_multiplier = float(bounded_prefetch(state, dataset, chrom, start, end, int(broad_multiplier), level))
    if getattr(dataset, "data_type", None) == "bigbed" and not effective_min_footprints:
        broad_multiplier = min(broad_multiplier, 2.0)
    broad_width = max(region_width, int(round(region_width * broad_multiplier)))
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
                terminal_bp=terminal_bp, hide_uncalled=hide_uncalled, exact_read_ids=exact_read_ids,
                allow_display_sample=allow_sampled_cache,
            )
            served_sampled = all_reads is not None

    from services.scoped_read_analysis import selected_analysis
    if (
        all_reads is None
        and selected_analysis.get()
        and read_ids is not None
        and not force_reload
        and not _has_unresolved_qualified_ids(read_ids, dataset)
    ):
        if not read_ids:
            return WorkingSet([], 0, 0, chrom, start, end)
        from services.lift.cohort import raw_qnames
        raw_ids = raw_qnames(read_ids, dataset) if dataset.data_type == "bam_livelift" else set(map(str, read_ids))
        # (Kept under the scoped key: looked up above; 3.1.5.)
        exact_native = bool(exact_read_ids and dataset.data_type != "bam_livelift")
        scope = decode_read_scope.set(dict(
            only_ids=raw_ids,
            raw_aliases=set() if exact_native else {re.sub(r'_\d+$', '', str(name)) for name in raw_ids},
            exact_ids=exact_native,
        ))
        try:
            scoped_set = _build_working_set(state, dataset_id, chrom, start, end,
                spanning=spanning, min_footprints=min_footprints, hide_uncalled=hide_uncalled, read_ids=read_ids,
                include_methylation=include_methylation, include_layers=include_layers,
                requested_layers=requested_layers, include_layer_qualities=include_layer_qualities,
                quality_filters=quality_filters, build_bam_reads=build_bam_reads,
                build_bigbed_reads=build_bigbed_reads, load_bigbed_marks=load_bigbed_marks,
                stable_sampler=stable_sampler, sample_seed=sample_seed,
                infer_legacy_layers=infer_legacy_layers, legacy_nuc_min_size=legacy_nuc_min_size,
                broad_prefetch_multiplier=1, force_reload=True, exact_read_ids=exact_read_ids,
                allow_sampled_cache=allow_sampled_cache)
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
            _store_broad_cache_entry(
                state, broad_cache_key, all_reads, generation, epoch,
                lifted=getattr(dataset, "data_type", None) == "bam_livelift",
            )
        else:
            from services.sv_molecules import MoleculeBudgetError
            try:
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
                    expected_generation=generation,
                    expected_epoch=epoch,
                    expected_load_token=topology,
                )
            except MoleculeBudgetError:
                if broad_start >= start and broad_end <= end:
                    raise
                all_reads, broad_cache_key = _load_and_cache_broad_reads_singleflight(
                    state,
                    dataset=dataset,
                    dataset_id=dataset_id,
                    chrom=chrom,
                    viewport_start=start,
                    viewport_end=end,
                    broad_start=start,
                    broad_end=end,
                    broad_width=region_width,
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
                    expected_generation=generation,
                    expected_epoch=epoch,
                    expected_load_token=topology,
                )
            if all_reads is None:
                if not _generation_retry:
                    return _build_working_set(
                        state,
                        dataset_id,
                        chrom,
                        start,
                        end,
                        spanning=spanning,
                        min_footprints=min_footprints,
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
                        broad_prefetch_multiplier=requested_prefetch_multiplier,
                        force_reload=force_reload,
                        exact_read_ids=exact_read_ids,
                        allow_sampled_cache=allow_sampled_cache,
                        _generation_retry=True,
                    )
                return WorkingSet([], 0, 0, chrom, start, end)
    else:
        sink = working_set_cache_hit_sink.get()
        if sink is not None:
            sink.append(True)
        if working_set_probe.get():
            # Broad cache already covers this view: answer view_is_cached() without projecting or repacking the cohort.
            return WorkingSet([], 0, 0, chrom, start, end)

    bc_start = broad_cache_key[2] if broad_cache_key else broad_start
    bc_end = broad_cache_key[3] if broad_cache_key else broad_end
    # A cached working set already contains the overlay (and its quality
    # filters). Fetch scan tables only when rows actually need projecting.
    if overlay_key:
        scan_overlay = prepare_scan_overlay(state, dataset_id, chrom, start, end)
    cohort_description = {}
    reparse_methyl: Optional[list] = (
        []
        if (include_methylation and getattr(dataset, "data_type", None) == "bam" and (bc_start < start or (bc_end is not None and bc_end > end)))
        else None
    )
    outer_span_sink = pre_qf_spanning_sink.get()
    local_pre_qf_spans: Optional[dict[tuple, bool]] = {} if (quality_filters or outer_span_sink is not None) else None
    span_token = pre_qf_spanning_sink.set(local_pre_qf_spans) if local_pre_qf_spans is not None else None
    try:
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
            bc_end=bc_end,
            row_filter=display_row_filter(dataset),
            cohort_out=cohort_description,
            overlay=scan_overlay,
            methylation_reparse_out=reparse_methyl,
            broad_cache_key=broad_cache_key,
            exact_read_ids=exact_read_ids,
        )
        if reparse_methyl:
            # Cropping lost all modification/deamination marks on a BAM read whose
            # narrow fetch may trigger IUPAC/mismatch fallbacks; reload exact [start, end).
            exact_reads = _load_broad_reads(
                dataset=dataset,
                dataset_id=dataset_id,
                chrom=chrom,
                broad_start=start,
                broad_end=end,
                broad_width=region_width,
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
            cohort_description = {}
            if local_pre_qf_spans is not None:
                local_pre_qf_spans.clear()
            viewport_reads, total_overlapping, total_spanning = _viewport_reads_from_broad(
                state=state,
                all_reads=exact_reads,
                dataset=dataset,
                region_width=region_width,
                bc_start=start,
                start=start,
                end=end,
                spanning=spanning,
                min_footprints=effective_min_footprints,
                read_ids=read_ids,
                include_methylation=include_methylation,
                layer_key=layer_key,
                include_layer_qualities=include_layer_qualities,
                quality_filters=quality_filters,
                bc_end=end,
                row_filter=display_row_filter(dataset),
                cohort_out=cohort_description,
                overlay=scan_overlay,
                exact_read_ids=exact_read_ids,
            )
        elif getattr(dataset, "data_type", None) == "bam" and (bc_start < start or (bc_end is not None and bc_end > end)):
            affected_qnames, _affected_owners = _offscreen_primary_split_qnames(
                all_reads, start, end, bc_start, bc_end,
            )
            if affected_qnames:
                rescued_raw = _load_split_rescue_reads(
                    affected_qnames=affected_qnames,
                    dataset=dataset,
                    dataset_id=dataset_id,
                    chrom=chrom,
                    start=start,
                    end=end,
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
                if rescued_raw:
                    existing_keys = _existing_overlap_keys(state, all_reads, start - bc_start, region_width, layer_key)
                    unique_rescued = _dedup_rescued_raw(rescued_raw, existing_keys)
                    if unique_rescued:
                        rescued_vp, r_ov, r_sp = _viewport_reads_from_broad(
                            state=state,
                            all_reads=unique_rescued,
                            dataset=dataset,
                            region_width=region_width,
                            bc_start=start,
                            start=start,
                            end=end,
                            spanning=spanning,
                            min_footprints=effective_min_footprints,
                            read_ids=read_ids,
                            include_methylation=include_methylation,
                            layer_key=layer_key,
                            include_layer_qualities=include_layer_qualities,
                            quality_filters=quality_filters,
                            bc_end=end,
                            row_filter=display_row_filter(dataset),
                            overlay=scan_overlay,
                            exact_read_ids=exact_read_ids,
                        )
                        if r_ov:
                            if isinstance(viewport_reads, PackedReads):
                                builder = PackedReadBuilder()
                                for r in viewport_reads:
                                    builder.append(r)
                                for r in rescued_vp:
                                    builder.append(r)
                                viewport_reads = builder.finish()
                            else:
                                viewport_reads = list(viewport_reads) + list(rescued_vp)
                            total_overlapping += r_ov
                            total_spanning += r_sp
    finally:
        if span_token is not None:
            pre_qf_spanning_sink.reset(span_token)
    if local_pre_qf_spans and outer_span_sink is not None:
        outer_span_sink.update(local_pre_qf_spans)
    sampling_metadata = sampling_info(all_reads, start, end, total_overlapping, total_spanning) if level else None
    if sampling_metadata:
        from services.lift.reads import is_lifted, scoped_sampling_info
        if is_lifted(dataset):
            sampling_metadata = scoped_sampling_info(sampling_metadata)
        if decode_read_scope.get() is not None or cluster_sample is not None:
            sampling_metadata['fraction'] = sampling_metadata['kept'] / max(1, sampling_metadata['total'])
        total_overlapping = sampling_metadata['total']
        total_spanning = sampling_metadata['total_spanning']
    if served_sampled and all_reads is not None and not (selected_analysis.get() and read_ids is not None):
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

    if active_excluded:
        viewport_reads = [
            r for r in viewport_reads
            if not read_matches_id_filter(r, active_excluded)
        ]
    if active_filter_groups:
        # Defense-in-depth for any row not filtered inside _viewport_reads_from_broad.
        # Preserve overlap/spanning totals already computed after conjunctive membership filtering
        # and before spanning selection (Round 26 M6 / Round 34 H5).
        from services.read_selection import compile_filter_groups, read_matches_compiled_groups
        compiled_vp_groups = compile_filter_groups(active_filter_groups)
        viewport_reads = [
            r for r in viewport_reads
            if read_matches_compiled_groups(r, compiled_vp_groups)
        ]
    if active_structured:
        # Apply structured scope predicates (union_scopes, exactness, exclusions, notebook)
        # BEFORE strand filtering and max_working_reads caps so unrelated rows never steal cap slots (Round 36 M2).
        from services.read_selection import read_matches_compiled_scope
        viewport_reads = [
            r for r in viewport_reads
            if read_matches_compiled_scope(r, active_structured)
        ]

    if active_strand and getattr(dataset, "data_type", None) != "bam_livelift":
        # Enforce requested DAF strand on qualified rows BEFORE cap_working_reads_preserving_pins
        # so wrong-strand qualified rows never steal cap slots (Round 33 H5/H6).
        from services.read_strand import filter_reads_by_strand, strand_calls, strand_totals
        stranded_vp = filter_reads_by_strand(viewport_reads, active_strand, strand_calls(state, dataset_id))
        total_overlapping, total_spanning = strand_totals(
            viewport_reads, stranded_vp, total_overlapping, region_width,
        )
        viewport_reads = stranded_vp

    from services.cluster_sample import assigned_cluster_scope
    if (
        not assigned_cluster_scope.get()
        and (read_ids is None or low_memory)
        and state.max_working_reads
        and state.max_working_reads > 0
        and len(viewport_reads) > state.max_working_reads
    ):
        viewport_reads = cap_working_reads_preserving_pins(
            viewport_reads,
            state.max_working_reads,
            seed=f"{sample_seed}:working_set:{dataset_id}:{chrom}",
        )

    t1 = time.time()
    if t1 - t0 > 0.01:
        log_working_set_diagnostic(f"  Working set: {dataset_id} {len(viewport_reads)} reads ({total_spanning} spanning) in {t1-t0:.3f}s")

    working_set = WorkingSet(viewport_reads, total_overlapping, total_spanning, chrom, start, end)
    working_set.sampling = sampling_metadata
    if local_pre_qf_spans:
        working_set._pre_qf_spans = local_pre_qf_spans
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
    out._sv_summary_memo = OrderedDict()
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
    defer = False
    if pack and isinstance(state._working_set_cache, ByteCache) and len(viewport_reads) >= 4096:
        if (
            _should_defer_pack(state, state._working_set_cache, viewport_reads)
            and _prepare_deferred_store(
                state, state._working_set_cache, key, (working_set, 0.0),
                display_index=False, is_working_set=True,
            )
        ):
            retained = working_set
            defer = True
        else:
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


def _has_unresolved_qualified_ids(read_ids, dataset) -> bool:
    """Native multi-library datasets qualify rows with opaque ``alignment-record:...`` IDs
    after decoding (``qualified_display_rows``); raw BAM QNAME pre-filtering cannot match
    those opaque IDs, whereas ordinary QNAMEs still match raw BAM records directly (Round 31 M2)."""
    if not read_ids or getattr(dataset, "data_type", None) == "bam_livelift":
        return False
    return any(str(rid).startswith("alignment-record:") for rid in read_ids)


required_read_strand: ContextVar[Optional[str]] = ContextVar("required_read_strand", default=None)


@contextmanager
def requiring_read_strand(strand: Optional[str]):
    norm = str(strand).strip().upper() if strand else None
    if norm not in ("CT", "GA"):
        norm = None
    token = required_read_strand.set(norm)
    try:
        yield
    finally:
        required_read_strand.reset(token)


@wraps(_build_working_set)
def build_working_set(state, dataset_id, chrom, start, end, **kwargs):
    """Cap explicit analysis cohorts, unrestricted Low-memory refills, strand-filtered scopes,
    and ordinary conjunctive filters before BAM tags are decoded in Low memory
    (Round 28 M5/M6/M8, Round 29 M7/M8, Round 31 M1)."""
    from services.read_pins import current_pins
    from services.read_sampling import decode_read_scope
    from services.server_activity import track_phase_or_activity
    ids = kwargs.get('read_ids')
    cap = int(getattr(state, 'max_working_reads', 0) or 0)
    ds = state.get_dataset(dataset_id)
    req_strand = required_read_strand.get()
    with track_phase_or_activity("working_set", "Loading reads…", state=state, dataset=dataset_id, phase="building working set"):
        pins_raw = set(current_pins())
        fitted_raw = set(refill_fitted_ids.get() or ())
        groups = conjunctive_filter_groups.get()
        has_qual_ids = _has_unresolved_qualified_ids(ids, ds)
        has_qual_pin = any(str(pin).startswith("alignment-record:") for pin in pins_raw)
        has_qual_fitted = _has_unresolved_qualified_ids(fitted_raw, ds)
        has_qual_groups = bool(groups) and any(_has_unresolved_qualified_ids(g, ds) for g in groups)
        # Native multi-library datasets (molecule_groups) store inferred strand calls under
        # post-decode qualified analysis_id keys, so raw pre-admission QNAME lookup cannot see
        # cached calls on tight zooms; defer to post-qualification strand filtering before
        # cap_working_reads_preserving_pins in _build_working_set (Round 33 H5).
        is_multi_lib_strand = bool(req_strand) and bool(getattr(ds, "molecule_groups", None))
        from services.cluster_sample import assigned_cluster_scope
        use_low_scoped = (
            not assigned_cluster_scope.get()
            and getattr(ds, 'data_type', None) != 'bam_livelift'
            and getattr(state, 'performance', {}).get('effective') == 'low'
            and bool(cap)
            and structured_read_scope.get() is None
            and not has_qual_ids
            and not has_qual_pin
            and not has_qual_fitted
            and not has_qual_groups
            and not is_multi_lib_strand
            and (
                ids is not None
                or (groups is not None)
                or bool(fitted_raw)
                or bool(req_strand)
            )
        )
        if not use_low_scoped:
            return _build_working_set(state, dataset_id, chrom, start, end, **kwargs)
        excl = set(excluded_read_ids.get() or ())
        exact_ids = bool(kwargs.get('exact_read_ids', False))
        all_ids = set(map(str, ids)) if ids is not None else None
        if all_ids is not None and excl and exact_ids:
            all_ids = {name for name in all_ids if not read_matches_id_filter(name, excl)}
            if not all_ids:
                return WorkingSet([], 0, 0, chrom, start, end)
        pins = {p for p in pins_raw if not (excl and read_matches_id_filter(p, excl))}
        fitted = {f for f in fitted_raw if not (excl and read_matches_id_filter(f, excl))}
        has_preserve = bool(pins or fitted)
        raw_aliases = (
            set() if (all_ids is None or exact_ids) else {
                re.sub(r'_\d+$', '', name) for name in all_ids
                if not name.startswith(('alignment-record:', 'lift-cohort:v1 ', 'lift-record:v1 '))
            }
        )
        spanning_bounds = (int(start), int(end)) if kwargs.get('spanning') else None
        cached_strand_map = None
        if req_strand:
            from services.read_strand import filter_reads_by_strand, strand_calls
            cached_strand_map = strand_calls(state, dataset_id)
        retry_exact_exclude: set[str] = set()
        last_ws = None
        # Backfill loop: if an admitted read fails post-decode projected spanning, strand, or quality
        # filtering while eligible candidates were cap-rejected, exclude ONLY the exact dropped
        # molecule IDs (never numeric-suffix siblings: Round 30 M11) until cap is met or no
        # further cap-rejected candidates remain (Round 29 M7 / Round 30 M12 / Round 32 M1-M2).
        for _attempt in range(1024):
            telemetry: dict = {}
            scope_dict = dict(
                only_ids=set(all_ids) if all_ids is not None else None,
                raw_aliases=raw_aliases,
                conjunctive_groups=groups,
                max_records=None if has_preserve else cap,
                tier_cap=cap if has_preserve else None,
                pin_ids=pins if has_preserve else (),
                fitted_ids=fitted if has_preserve else (),
                exact_ids=exact_ids,
                exclude_ids=excl,
                exact_exclude_ids=retry_exact_exclude,
                spanning_bounds=spanning_bounds,
                required_strand=req_strand,
                cached_strands=cached_strand_map,
                _telemetry=telemetry,
            )
            token = decode_read_scope.set(scope_dict)
            try:
                call_kwargs = {**kwargs, 'force_reload': True, 'broad_prefetch_multiplier': 1}
                if all_ids is not None:
                    call_kwargs['read_ids'] = list(all_ids)
                ws = _build_working_set(state, dataset_id, chrom, start, end, **call_kwargs)
            finally:
                decode_read_scope.reset(token)
            last_ws = ws
            surviving_reads = (
                filter_reads_by_strand(ws.reads, req_strand, cached_strand_map)
                if req_strand else ws.reads
            )
            if len(surviving_reads) >= cap or not telemetry.get("cap_rejected"):
                return ws
            kept_names = {str(r.get("id") or "") for r in surviving_reads}
            newly_dropped = {n for n in telemetry.get("admitted", ()) if n not in kept_names and n not in retry_exact_exclude}
            if not newly_dropped:
                return ws
            retry_exact_exclude |= newly_dropped
        return last_ws
