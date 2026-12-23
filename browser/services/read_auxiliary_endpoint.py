"""Endpoint workflow helpers for auxiliary read routes."""
from __future__ import annotations

import hashlib
import io
import os
import threading
import time
import zlib
from collections.abc import Sequence
from typing import Dict, Optional

import numpy as np
from PIL import Image

from services.accessibility_tracks import meta_line_plot
from services.signal_evidence import request_spanning
from services.bam_handles import get_bam_handle
from services.bigbed_handles import get_bigbed_handle
from services.fire_tracks import compute_fire_track
from services.query_params import parse_optional_csv_list, resolve_dataset_id
from services.read_compile import compile_reads_from_regions
from services.read_coverage import compute_binned_read_coverage, log_coverage_diagnostic
from services.read_metrics import normalize_sample_seed, random_state_from_seed
from services.read_rendering import render_reads_to_image
from services.read_route_helpers import (
    log_read_diagnostic as _log_read_diagnostic,
    query_bool as _query_bool,
)
from services.read_sorting import sort_reads_by_accessibility, sort_reads_by_kmeans
from utils.chrom import get_chrom_variants
from services.peak_scanning import remember_peak_regions, stored_peak_regions_for


def get_reads_image_payload(
    state,
    *,
    chrom: str,
    start: int,
    end: int,
    spanning: bool = False,
    max_reads: int = 1000,
    row_height: int = 3,
    use_cluster: bool = False,
    dataset_id: Optional[str] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> dict:
    chrom = state.translate_chrom(chrom)
    dataset_id = resolve_dataset_id(state, dataset_id)
    reads_df = state.get_reads(chrom, start, end, spanning, dataset_id=dataset_id)

    if reads_df.empty:
        img = Image.new("RGB", (100, 20), (255, 255, 255))
    else:
        if len(reads_df) > max_reads:
            reads_df = reads_df.iloc[np.linspace(0, len(reads_df) - 1, max_reads, dtype=int)].reset_index(drop=True)

        assignments = None
        order = None
        if use_cluster:
            # Clusters belong to the dataset; its stored sort order indexes the
            # compact working set, not these rows, so order the rows by cluster
            # here (unassigned last, otherwise as loaded).
            dataset = state.get_dataset(dataset_id) if dataset_id else None
            assignments = dict(getattr(dataset, "cluster_assignments", None) or {})
            if assignments and "read_id" in reads_df.columns:
                ids = reads_df["read_id"].astype(str).tolist()
                order = sorted(
                    range(len(ids)),
                    key=lambda i: (assignments.get(ids[i]) is None or assignments.get(ids[i]) < 0,
                                   assignments.get(ids[i]) or 0, i),
                )
        img = render_reads_to_image(
            reads_df,
            cluster_assignments=assignments,
            sorted_indices=order,
            max_width=width or 2000,
            row_height=row_height,
        ) or Image.new("RGB", (100, 20), (255, 255, 255))

    # The requested size, exactly (binning only narrows by whole factors).
    size = (width or img.width, height or img.height)
    if size != (img.width, img.height):
        img = img.resize(size, Image.NEAREST)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return {
        "content": buf.getvalue(),
        "media_type": "image/png",
        "headers": {
            "X-Read-Count": str(len(reads_df)),
            "X-Width": str(img.width),
            "X-Height": str(img.height),
        },
    }


def get_reads_info_payload(state, *, chrom: str, start: int, end: int, spanning: bool = False,
                           dataset_id: Optional[str] = None) -> dict:
    chrom = state.translate_chrom(chrom)
    dataset_id = resolve_dataset_id(state, dataset_id)
    return {"count": len(state.get_reads(chrom, start, end, spanning, dataset_id=dataset_id))}


def clear_cache_payload(state) -> dict:
    state.clear_cache()
    for name in ("_coverage_payload_cache", "_fire_payload_cache"):
        getattr(state, name, {}).clear()
    from services.variant_carriers import clear_cache as clear_variant_carriers
    clear_variant_carriers()   # the Variants carrier façade's results (3.2.1)
    _log_read_diagnostic("Cleared all caches (broad cache and methylation cache)")
    return {"success": True, "message": "Cache cleared"}


# The workspace read settings a page (or the API) has set. A page opened later on the same
# workspace (another window, a reload) adopts the server's values for these on load instead of
# sending its own defaults, which would change what every other open window shows.
READ_SETTINGS = ("quality_filters", "legacy_layer_inference", "read_end_footprints")
_READ_SETTINGS_INIT_LOCK = threading.Lock()


def read_settings_set(state) -> set:
    """The names (READ_SETTINGS) a client has set on this workspace's state (a fresh
    workspace or visitor state starts with none). Stored with a normal attribute write,
    so a genome view (panel_genome=...) writes it through to its workspace."""
    held = getattr(state, "read_settings_set_by_client", None)
    if held is not None:
        return held
    with _READ_SETTINGS_INIT_LOCK:
        held = getattr(state, "read_settings_set_by_client", None)
        if held is None:
            held = set()
            state.read_settings_set_by_client = held
        return held


def _workspace(state):
    """The workspace state itself for a genome view (panel_genome=...): a view's attributes are a copy made when
    the request started, so settings are read from the workspace, never from that copy."""
    return state.__dict__.get("_genome_base", state)


def _revision_counter(state) -> dict:
    """The workspace's one counter object. Shared by reference, so a genome view (panel_genome=..., a shallow copy
    of the state's attributes) counts on the same one; created with a normal attribute write (through to the
    workspace from a view). Forked sessions and workspaces start their own."""
    counter = getattr(state, "read_settings_counter", None)
    if isinstance(counter, dict):
        return counter
    with _READ_SETTINGS_INIT_LOCK:
        counter = getattr(state, "read_settings_counter", None)
        if not isinstance(counter, dict):
            counter = {"revision": 0}
            state.read_settings_counter = counter
        return counter


def read_settings_revision(state) -> int:
    """Counts changes to this workspace's read settings (READ_SETTINGS). Open windows compare it on focus and on a
    poll, and adopt the server's settings when another window changed them (3.1.5). Lock-free for heartbeat."""
    counter = getattr(state, "read_settings_counter", None)
    return int(counter["revision"]) if isinstance(counter, dict) else 0


def _bump_revision(state) -> int:
    counter = _revision_counter(state)
    counter["revision"] += 1
    return counter["revision"]


def _normalized_filter_layer(layer) -> str:
    """A filter's layer as pages name it ('nucleosome' -> 'nuc', 'msp' -> 'fire'; '*' or unknown -> '*'),
    so a page that adopts the server's filters confirms exactly what the server applies."""
    from services.layer_aliases import normalize_annotation_layer
    raw = "*" if layer is None else str(layer).strip()
    if raw == "*":
        return "*"
    return normalize_annotation_layer(raw) or raw


def set_quality_filters_payload(state, body: dict) -> dict:
    from services.genome_loading import state_lock
    from services.workspace_generation import assert_workspace_not_publishing, check_request_generation
    filters = body.get("filters", [])
    valid = []
    for quality_filter in filters:
        if quality_filter.get("min_value", 0) > 0:
            valid.append({
                "layer": _normalized_filter_layer(quality_filter.get("layer", "*")),
                "quality_name": quality_filter.get("quality_name", "nq"),
                "min_value": int(quality_filter["min_value"]),
            })
    ws = _workspace(state)
    with state_lock(ws):
        assert_workspace_not_publishing(ws, context="Quality filters")
        check_request_generation(ws, context="Quality filters")
        changed = ws.set_quality_filters(valid) is not False
        read_settings_set(ws).add("quality_filters")
        if changed:
            _bump_revision(ws)
        rev = read_settings_revision(ws)
    return {"success": True, "active_filters": len(valid), "changed": changed, "revision": rev}


def get_quality_filters_payload(state) -> dict:
    # ``set``: a client has set them on this workspace (a page joining it adopts them).
    from services.genome_loading import state_lock
    from services.workspace_generation import assert_workspace_not_publishing
    ws = _workspace(state)
    with state_lock(ws):
        assert_workspace_not_publishing(ws, context="Quality filters")
        return {"filters": list(ws.quality_filters), "set": "quality_filters" in read_settings_set(ws)}


def set_legacy_layer_inference_payload(state, body: dict) -> dict:
    from services.genome_loading import state_lock
    from services.workspace_generation import assert_workspace_not_publishing, check_request_generation
    enabled = _query_bool(body.get("enabled", True), True)
    try:
        nuc_min_size = int(body.get("nuc_min_size", 90))
    except (TypeError, ValueError):
        nuc_min_size = 90
    ws = _workspace(state)
    with state_lock(ws):
        assert_workspace_not_publishing(ws, context="Legacy layer inference")
        check_request_generation(ws, context="Legacy layer inference")
        changed = ws.set_legacy_layer_inference(enabled, nuc_min_size) is not False
        read_settings_set(ws).add("legacy_layer_inference")
        if changed:
            _bump_revision(ws)
        return {
            "success": True,
            "changed": changed,
            "revision": read_settings_revision(ws),
            "enabled": ws.infer_legacy_layers,
            "nuc_min_size": ws.legacy_nuc_min_size,
        }


def read_end_footprints_payload(state) -> dict:
    from services.compact_read_loader import SHORT_TERMINAL_FOOTPRINT_BP, SHORT_TERMINAL_FOOTPRINT_MAX_END_GAP_BP
    ws = _workspace(state)
    return {
        "hide_short": bool(getattr(ws, "drop_short_terminal_footprints", True)),
        "min_bp": int(getattr(ws, "short_terminal_footprint_bp", SHORT_TERMINAL_FOOTPRINT_BP)),
        "max_end_gap_bp": SHORT_TERMINAL_FOOTPRINT_MAX_END_GAP_BP,
    }


def set_read_end_footprints_payload(state, body: dict) -> dict:
    """Drop (hide_short=true, the default) or keep read-end footprints shorter
    than the cutoff, for display and analyses (clears the read caches)."""
    from services.genome_loading import state_lock
    from services.workspace_generation import assert_workspace_not_publishing, check_request_generation
    ws = _workspace(state)
    with state_lock(ws):
        assert_workspace_not_publishing(ws, context="Read-end footprints")
        check_request_generation(ws, context="Read-end footprints")
        changed = bool(ws.set_short_terminal_footprints(_query_bool(body.get("hide_short", True), True)))
        read_settings_set(ws).add("read_end_footprints")
        if changed:
            _bump_revision(ws)
        return {"success": True, "changed": changed, **read_end_footprints_payload(ws), "revision": read_settings_revision(ws)}


def join_read_settings_payload(state, body: dict) -> dict:
    """A page opening on this workspace (3.1.5): for each setting it sends (``quality_filters``:
    {filters}, ``legacy_layer_inference``: {enabled, nuc_min_size}, ``read_end_footprints``:
    {hide_short}), keep the value a client already set, else apply the page's. One step on the
    server, so a value set by another window meanwhile is never replaced. Answers what the
    server applies for each, with ``adopted`` (the page takes the server's) and ``changed``."""
    from services.genome_loading import state_lock
    from services.workspace_generation import assert_workspace_not_publishing, check_request_generation
    state = _workspace(state)
    with state_lock(state):
        assert_workspace_not_publishing(state, context="Join read settings")
        check_request_generation(state, context="Join read settings")
        held = read_settings_set(state)
        out: dict = {}
        if isinstance(body.get("quality_filters"), dict):
            if "quality_filters" in held:
                out["quality_filters"] = {"filters": state.quality_filters, "adopted": True, "changed": False}
            else:
                result = set_quality_filters_payload(state, body["quality_filters"])
                out["quality_filters"] = {"filters": state.quality_filters, "adopted": False, "changed": result["changed"]}
        if isinstance(body.get("legacy_layer_inference"), dict):
            if "legacy_layer_inference" in held:
                out["legacy_layer_inference"] = {**get_legacy_layer_inference_payload(state), "adopted": True, "changed": False}
            else:
                result = set_legacy_layer_inference_payload(state, body["legacy_layer_inference"])
                out["legacy_layer_inference"] = {**result, "adopted": False}
        if isinstance(body.get("read_end_footprints"), dict):
            if "read_end_footprints" in held:
                out["read_end_footprints"] = {**read_end_footprints_payload(state), "adopted": True, "changed": False}
            else:
                result = set_read_end_footprints_payload(state, body["read_end_footprints"])
                out["read_end_footprints"] = {**result, "adopted": False}
        out["revision"] = read_settings_revision(state)
        return out


def get_read_settings_payload(state) -> dict:
    """The workspace's read settings with their revision, for an open window to check it still shows them."""
    from services.genome_loading import state_lock
    state = _workspace(state)
    with state_lock(state):
        return {
            "revision": read_settings_revision(state),
            "quality_filters": get_quality_filters_payload(state),
            "legacy_layer_inference": get_legacy_layer_inference_payload(state),
            "read_end_footprints": get_read_end_footprints_payload(state),
        }


def capture_read_settings_snapshot(state) -> dict:
    """Authoritative, normalized read-settings snapshot for sessions and checkpoints.

    Reads the base workspace without mutating lightweight test states.
    """
    from services.compact_read_loader import SHORT_TERMINAL_FOOTPRINT_BP, SHORT_TERMINAL_FOOTPRINT_MAX_END_GAP_BP
    ws = _workspace(state)
    held = getattr(ws, "read_settings_set_by_client", None)
    held_set = set(held) if isinstance(held, (set, list, tuple)) else set()
    counter = getattr(ws, "read_settings_counter", None)
    revision = int(counter.get("revision", 0)) if isinstance(counter, dict) else 0
    filters = [
        {
            "layer": _normalized_filter_layer(f.get("layer", "*")),
            "quality_name": str(f.get("quality_name", "nq")),
            "min_value": int(f["min_value"]),
        }
        for f in (getattr(ws, "quality_filters", None) or [])
        if isinstance(f, dict) and int(f.get("min_value", 0) or 0) > 0
    ]
    return {
        "revision": revision,
        "quality_filters": {
            "filters": filters,
            "set": "quality_filters" in held_set,
        },
        "legacy_layer_inference": {
            "enabled": bool(getattr(ws, "infer_legacy_layers", True)),
            "nuc_min_size": int(getattr(ws, "legacy_nuc_min_size", 90)),
            "set": "legacy_layer_inference" in held_set,
        },
        "read_end_footprints": {
            "hide_short": bool(getattr(ws, "drop_short_terminal_footprints", True)),
            "min_bp": int(getattr(ws, "short_terminal_footprint_bp", SHORT_TERMINAL_FOOTPRINT_BP)),
            "max_end_gap_bp": SHORT_TERMINAL_FOOTPRINT_MAX_END_GAP_BP,
            "set": "read_end_footprints" in held_set,
        },
    }


def restore_read_settings_snapshot(state, saved: Optional[dict], *, min_revision: int = 0) -> dict:
    """Atomically apply a saved read-settings snapshot onto ``state``.

    Advances the workspace revision past ``max(current_revision, min_revision)`` so
    any open window comparing revisions adopts the restored values instead of
    writing stale local settings back.
    """
    from services.compact_read_loader import SHORT_TERMINAL_FOOTPRINT_BP
    ws = _workspace(state)
    if not isinstance(saved, dict):
        return capture_read_settings_snapshot(ws)

    # 1. Quality filters
    qf_block = saved.get("quality_filters")
    raw_filters = qf_block.get("filters", []) if isinstance(qf_block, dict) else (qf_block if isinstance(qf_block, list) else [])
    valid_filters = []
    for f in raw_filters or []:
        if isinstance(f, dict) and int(f.get("min_value", 0) or 0) > 0:
            valid_filters.append({
                "layer": _normalized_filter_layer(f.get("layer", "*")),
                "quality_name": str(f.get("quality_name", "nq")),
                "min_value": int(f["min_value"]),
            })
    if hasattr(ws, "set_quality_filters"):
        ws.set_quality_filters(valid_filters)
    else:
        ws.quality_filters = valid_filters

    # 2. Legacy layer inference
    lli = saved.get("legacy_layer_inference") if isinstance(saved.get("legacy_layer_inference"), dict) else {}
    lli_enabled = _query_bool(lli.get("enabled", True), True)
    try:
        lli_min_size = int(lli.get("nuc_min_size", 90))
    except (TypeError, ValueError):
        lli_min_size = 90
    if hasattr(ws, "set_legacy_layer_inference"):
        ws.set_legacy_layer_inference(lli_enabled, lli_min_size)
    else:
        ws.infer_legacy_layers = lli_enabled
        ws.legacy_nuc_min_size = lli_min_size

    # 3. Short read-end footprints
    ref_block = saved.get("read_end_footprints") if isinstance(saved.get("read_end_footprints"), dict) else {}
    hide_short = _query_bool(ref_block.get("hide_short", True), True)
    try:
        min_bp = int(ref_block.get("min_bp", SHORT_TERMINAL_FOOTPRINT_BP))
    except (TypeError, ValueError):
        min_bp = SHORT_TERMINAL_FOOTPRINT_BP
    if hasattr(ws, "set_short_terminal_footprints"):
        ws.set_short_terminal_footprints(hide_short)
    else:
        ws.drop_short_terminal_footprints = hide_short
    ws.short_terminal_footprint_bp = min_bp

    # 4. Client-set flags: mark all restored settings as authoritative so a joining window adopts them.
    held = read_settings_set(ws)
    held.clear()
    for name in READ_SETTINGS:
        block = saved.get(name)
        if isinstance(block, dict) and block.get("set", True):
            held.add(name)
        elif name in saved:
            held.add(name)

    # 5. Advance revision strictly past current & min_revision
    counter = _revision_counter(ws)
    counter["revision"] = max(int(counter.get("revision", 0)), int(min_revision)) + 1
    return get_read_settings_payload(ws)


def get_read_end_footprints_payload(state) -> dict:
    from services.genome_loading import state_lock
    from services.workspace_generation import assert_workspace_not_publishing
    ws = _workspace(state)
    with state_lock(ws):
        assert_workspace_not_publishing(ws, context="Read-end footprints")
        return {**read_end_footprints_payload(ws), "set": "read_end_footprints" in read_settings_set(ws)}


def get_legacy_layer_inference_payload(state) -> dict:
    from services.genome_loading import state_lock
    from services.workspace_generation import assert_workspace_not_publishing
    ws = _workspace(state)
    with state_lock(ws):
        assert_workspace_not_publishing(ws, context="Legacy layer inference")
        return {
            "enabled": getattr(ws, "infer_legacy_layers", True),
            "nuc_min_size": getattr(ws, "legacy_nuc_min_size", 90),
            "set": "legacy_layer_inference" in read_settings_set(ws),
        }


def _read_ids_cache_token(read_ids: Optional[Sequence[str]]) -> Optional[str]:
    """Stable cache token for an optional read_ids subset.

    None / empty -> None (uses the unscoped cache slot). Otherwise a short
    sha1 over the sorted, deduplicated ids so different subset shapes get
    distinct cache entries without exploding key memory.
    """
    if not read_ids:
        return None
    unique_sorted = sorted({str(rid) for rid in read_ids})
    if not unique_sorted:
        return None
    digest = hashlib.sha1(",".join(unique_sorted).encode("utf-8")).hexdigest()
    return f"ids:{len(unique_sorted)}:{digest[:16]}"


def get_meta_payload(
    state,
    *,
    chrom: str,
    start: int,
    end: int,
    dataset_id: Optional[str] = None,
    read_ids: Optional[Sequence[str]] = None,
) -> dict:
    """Compute nucleosome + subnucleosomal metaprofiles for a region.

    When ``read_ids`` is supplied, the profile is computed only over reads in
    that subset (subsetting happens locally on the fetched reads DataFrame).
    The caller does NOT have to install a Jupyter filter first — that
    workflow is fragile (every consumer of the filter has to be aware) and
    couples the metaprofile to global mutable state.
    """
    chrom = state.translate_chrom(chrom)
    dataset_id = resolve_dataset_id(state, dataset_id)
    if not dataset_id:
        return {"nucleosome_profile": [], "subnuc_profile": [], "dataset_id": None}

    if read_ids is not None and len(read_ids) == 0:
        # An explicit empty subset (a selection matching no reads): no profile,
        # never the whole dataset's, and nothing cached.
        return {"nucleosome_profile": [], "subnuc_profile": [], "dataset_id": dataset_id}

    read_ids_token = _read_ids_cache_token(read_ids)
    from services.signal_evidence import signal_filter_key
    from services.background_work import dataset_identity
    from services.signal_evidence import read_call_key, read_policy_key, request_hide_uncalled
    # The dense reads follow Min footprints' uncalled-read rule (Dataset.get_reads): one entry per setting.
    cache_key = (dataset_id, chrom, start, end, read_ids_token, read_call_key())
    if str(chrom).startswith("meta:"):
        from services.meta_locus_jobs import meta_load_token
        cache_key += meta_load_token(chrom)  # the view changes under the same contig
    if read_policy_key():   # the duplicate / QC-fail toggles (default: hidden, the key unchanged)
        cache_key += (read_policy_key(),)
    from services.read_policy import ReadPolicy
    _policy = ReadPolicy.capture(state)
    if _policy.quality:     # the layer-quality rules the dense decode applies (audit 63 B-M9)
        cache_key += (_policy.quality,)
    sources = dataset_identity(state, [dataset_id])
    if any(signal_filter_key(state)) or any(source[2] for source in sources):
        cache_key += (signal_filter_key(state), sources)
    # Lookup, expiry, LRU order and eviction under the lock that invalidation
    # holds: two requests expiring the same entry must not both delete it.
    from services.working_sets import _broad_cache_sync

    cache_lock, _inflight = _broad_cache_sync(state)
    with cache_lock:
        cached = state._meta_profile_cache.get(cache_key)
        if cached is not None:
            cached_nucs, cached_smalls, timestamp = cached
            if time.time() - timestamp < state._meta_profile_cache_timeout:
                state._meta_profile_cache.move_to_end(cache_key)
                return {"nucleosome_profile": cached_nucs, "subnuc_profile": cached_smalls, "dataset_id": dataset_id}
            state._meta_profile_cache.pop(cache_key, None)

    # Spanning reads only as the request asks (audit 63 B-M9: always spanning; the key already had the toggle).
    from services.signal_evidence import request_spanning
    with _policy.applied():   # the key's policy, state's layer-quality rules included, is the decode's (Codex r8 H7)
        reads_df = state.get_reads(chrom, start, end, request_spanning(), dataset_id)
    if reads_df.empty:
        return {"nucleosome_profile": [], "subnuc_profile": [], "dataset_id": dataset_id}

    if read_ids_token is not None:
        id_set = {str(rid) for rid in read_ids}
        if "read_id" in reads_df.columns:
            reads_df = reads_df[reads_df["read_id"].astype(str).isin(id_set)]
        else:
            # Defensive: loader contract is `read_id`, but if a custom loader
            # ever returns `id` instead, honor it rather than silently fail-open
            # by returning the unfiltered profile.
            for fallback_col in ("id", "name"):
                if fallback_col in reads_df.columns:
                    reads_df = reads_df[reads_df[fallback_col].astype(str).isin(id_set)]
                    break
        if reads_df.empty:
            return {"nucleosome_profile": [], "subnuc_profile": [], "dataset_id": dataset_id}

    nucs = meta_line_plot(reads_df, start, end, 90, 100000)
    smalls = meta_line_plot(reads_df, start, end, 10, 90)

    if len(nucs) > 500:
        step = len(nucs) // 500
        nucs, smalls = nucs[::step], smalls[::step]

    nucs_list = nucs.tolist()
    smalls_list = smalls.tolist()

    with cache_lock:
        state._meta_profile_cache[cache_key] = (nucs_list, smalls_list, time.time())
        state._meta_profile_cache.move_to_end(cache_key)
        from services.byte_cache import ByteCache
        while not isinstance(state._meta_profile_cache, ByteCache) and len(state._meta_profile_cache) > state._meta_profile_cache_max:
            state._meta_profile_cache.popitem(last=False)

    return {"nucleosome_profile": nucs_list, "subnuc_profile": smalls_list, "dataset_id": dataset_id}


def get_meta_all_payload(state, *, chrom: str, start: int, end: int, spanning: bool = True,
                         dataset_ids: Optional[list[str]] = None) -> dict:
    chrom = state.translate_chrom(chrom)
    results = {}
    # Only the listed datasets (in their order) when a list is given.
    ids = [ds_id for ds_id in dataset_ids if ds_id in state.dataset_order] if dataset_ids else state.dataset_order
    for ds_id in ids:
        reads_df = state.get_reads(chrom, start, end, spanning, ds_id)
        if reads_df.empty:
            results[ds_id] = {"nucleosome_profile": [], "subnuc_profile": []}
            continue

        nucs = meta_line_plot(reads_df, start, end, 90, 100000)
        smalls = meta_line_plot(reads_df, start, end, 10, 90)

        if len(nucs) > 500:
            step = len(nucs) // 500
            nucs, smalls = nucs[::step], smalls[::step]

        results[ds_id] = {"nucleosome_profile": nucs.tolist(), "subnuc_profile": smalls.tolist()}

    return {"profiles": results}


def genes_etag(state, chrom: str | None = None) -> str:
    """The loaded annotation's identity, as the gene responses' ETag: the browser revalidates every gene request
    (Cache-Control: no-cache) and gets 304 while the annotation is the same one. A max-age kept the previous
    annotation's genes for five minutes after another was loaded (yeast genes after switching to dm6's). With
    ``chrom``, the contig's topology too (circular or not, at which length): a circular contig's genes across the
    origin are drawn wrapped, so marking it circular changes the response."""
    gtf = getattr(state, "gtf_data", None)
    path = str(getattr(state, "gtf_path", None) or "")
    topology = ""
    if chrom is not None:
        from services.circular_genome import circular_topology_token
        try:
            topology = repr(circular_topology_token(state, chrom))
        except Exception:
            topology = "?"
    return f'W/"genes-{id(gtf):x}-{zlib.crc32(path.encode()):x}-{zlib.crc32(topology.encode()):x}"'


def get_genes_payload(state, *, chrom: str, start: int, end: int) -> dict:
    from services.circular_genome import circular_chrom_size, circular_region_wraps, circular_view_segments

    gtf_data = state.gtf_data  # one snapshot (an annotation can be replaced meanwhile: this runs in a thread)
    if gtf_data is None:
        return {
            "content": {"genes": [], "gtf_loaded": False},
            "headers": {"Cache-Control": "no-cache, no-store, must-revalidate"},
        }

    from services.gene_annotations import exon_table

    tx_df = gtf_data["transcripts"]
    ex_df = exon_table(gtf_data.get("exons"))

    if tx_df.empty:
        return {"content": {"genes": []}, "headers": {"Cache-Control": "no-cache"}}

    genes = []

    chrom_variants = get_chrom_variants(chrom)
    chrom_size = circular_chrom_size(state, chrom)
    if chrom_size and circular_region_wraps(start, end, chrom_size):
        windows = [
            (segment.ref_start, segment.ref_end, segment.logical_start - segment.ref_start)
            for segment in circular_view_segments(start, end, chrom_size)
        ]
    else:
        windows = [(start, end, 0)]
        if chrom_size:
            # A feature across the origin is stored as start..end past the
            # length: its part after the origin is drawn one turn back.
            windows.append((start + chrom_size, end + chrom_size, -chrom_size))

    for window_start, window_end, coord_shift in windows:
        visible = tx_df[
            (tx_df["chrom"].isin(chrom_variants))
            & (tx_df["start"] <= window_end)
            & (tx_df["end"] >= window_start)
        ]
        if coord_shift and chrom_size and coord_shift == -chrom_size and windows[0][2] == 0:
            visible = visible[visible["end"] > chrom_size]
        # The window's exons of the visible transcripts, grouped once (in table
        # order). Scanning the whole exon table per transcript took 0.6 s for
        # a 200 kb dm6 view and 4-6 s for 2 Mb (dm6, hg38).
        window_exons = ex_df[
            (ex_df["start"] <= window_end)
            & (ex_df["end"] >= window_start)
            & (ex_df["transcript_id"].isin(visible["transcript_id"]))
        ]
        exons_by_tx = {
            tx_id: [(int(lo), int(hi)) for lo, hi in zip(group["start"], group["end"])]
            for tx_id, group in window_exons.groupby("transcript_id", sort=False)
        }
        for _, tx in visible.iterrows():
            exons = exons_by_tx.get(tx["transcript_id"], [])
            biotype = tx.get("biotype", "") if "biotype" in tx.index else ""
            suffix = f":wrap{coord_shift}" if coord_shift else ""
            genes.append({
                "id": f"{tx['transcript_id']}{suffix}",
                "name": str(tx["gene_name"]),
                "chrom": str(tx["chrom"]),
                "start": int(tx["start"]) + coord_shift,
                "end": int(tx["end"]) + coord_shift,
                "strand": str(tx["strand"]),
                "biotype": str(biotype) if biotype else "",
                "exons": [
                    {"start": lo + coord_shift, "end": hi + coord_shift}
                    for lo, hi in exons
                ],
            })
    return {"content": {"genes": genes}, "headers": {"Cache-Control": "no-cache"}}


_FIRE_CACHE_TTL = 60


_STATE_CACHE_LOCK = threading.Lock()


def _state_cache(state, name: str) -> Dict[tuple, tuple]:
    """A cache that belongs to this session's state (sessions don't share results)."""
    cache = getattr(state, name, None)
    if cache is None:
        # Requests run in worker threads: create it once. setattr (not the
        # instance dict) so a panel-genome view stores it on its base state.
        with _STATE_CACHE_LOCK:
            cache = getattr(state, name, None)
            if cache is None:
                from services.byte_cache import shared_cache
                cache = shared_cache('coverage' if name == '_coverage_payload_cache' else 'profiles')
                try:
                    setattr(state, name, cache)
                except Exception:
                    pass
    return cache


def _source_identity(dataset) -> tuple:
    """What a dataset's results come from: its files (and their timestamps, so a
    file replaced under the same path or dataset id is not served from cache)."""
    pool = getattr(dataset, "read_pool", None)
    is_pool = isinstance(pool, dict)
    raw_paths = (
        list(pool.get("source_paths") or dataset.logical_paths())
        if is_pool and hasattr(dataset, "logical_paths")
        else list(getattr(dataset, "paths", None) or [])
    )
    identity = []
    for path in raw_paths:
        try:
            stat = os.stat(path)
            identity.append((str(path), stat.st_mtime_ns, stat.st_size))
        except (OSError, TypeError, ValueError):
            identity.append((str(path),))
    from services.lift.reads import lift_identity
    pool_sig = ((pool.get("membership_digest"), pool.get("generation")),) if is_pool else ()
    return (getattr(dataset, "id", None), getattr(dataset, "data_type", None), tuple(identity), *lift_identity(dataset), *pool_sig)


def get_fire_payload(state, *, chrom: str, start: int, end: int) -> dict:
    if state.fire_df is not None:
        from services.circular_genome import circular_query_segments_for_region

        query_segments = circular_query_segments_for_region(state, chrom, start, end)
        _fire_cache = _state_cache(state, "_fire_payload_cache")
        # Keyed by the loaded FIRE table too: another one (a new session, genome) recomputes.
        cache_key = (id(state.fire_df), chrom, start, end, tuple(query_segments or ()))
        now = time.time()
        if cache_key in _fire_cache:
            cached_result, cached_regions, cached_time, _table = _fire_cache[cache_key]
            if now - cached_time < _FIRE_CACHE_TTL:
                remember_peak_regions(state, cached_regions, chrom, start, end)
                return cached_result

        chrom_variants = get_chrom_variants(chrom)
        fire_track, regions = None, []
        for variant in chrom_variants:
            fire_track, _peaks, regions = compute_fire_track(
                state.fire_df,
                variant,
                start,
                end,
                query_segments=query_segments,
            )
            if fire_track.max() > 0:
                break
        if fire_track is None:
            fire_track = np.zeros(end - start)
        track_type = "fire"
    else:
        track_type = "none"
        regions = []
        fire_track = np.zeros(100)

    remember_peak_regions(state, regions, chrom, start, end)

    signal = fire_track.tolist()
    if len(signal) > 500:
        signal = signal[::len(signal) // 500]

    peaks_list = [
        {"start": int(start + region[0]), "end": int(start + region[1]), "index": i}
        for i, region in enumerate(regions)
    ]

    result = {
        "peaks": peaks_list,
        "signal": signal,
        "type": track_type,
    }

    if track_type == "fire":
        _fire_cache[cache_key] = (result, regions, time.time(), state.fire_df)
        from services.byte_cache import ByteCache
        if not isinstance(_fire_cache, ByteCache) and len(_fire_cache) > 50:
            oldest_key = next(iter(_fire_cache))
            del _fire_cache[oldest_key]

    return result


_COVERAGE_CACHE_TTL = 60


def _cached_pool_binned_coverage(
    state,
    dataset,
    *,
    chrom: str,
    start: int,
    end: int,
    bins: int,
    include_duplicates: bool,
    include_qcfail: bool,
    hide_uncalled: bool,
) -> Optional[tuple[list[int], int]]:
    """Compute binned read coverage and matched read count for an unmaterialized read-pool dataset."""
    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.packed_reads import PackedReads
    from services.read_coverage import _add_interval_coverage
    from services.read_policy import ReadPolicy
    from services.read_pools import get_pool_record, pool_chrom_windows, source_cache_matches_pool
    from services.signal_evidence import given_max_terminal_gap, request_spanning
    from services.working_sets import find_broad_cache_entry, read_load_token

    rec = get_pool_record(state, getattr(dataset, "id", ""))
    if rec is None:
        return None
    chrom_wins = pool_chrom_windows(rec.windows, chrom)
    if not chrom_wins:
        return ([0] * bins, 0)
    cur_policy = ReadPolicy.capture(state)
    if (
        len(rec.admissions) != 1
        or cur_policy.as_dict() != rec.source_policy
        or bool(hide_uncalled) != bool(cur_policy.hide_uncalled)
        or include_duplicates
        or include_qcfail
        or not rec.exact_qname_only
        or not source_cache_matches_pool(state, rec)
    ):
        return None
    if cur_policy.max_terminal_gap > 0 and given_max_terminal_gap() != cur_policy.max_terminal_gap:
        return None
    src_id = rec.metadata.get("source_dataset_id")
    if not src_id:
        return None
    src_token = read_load_token(state, chrom, short_terminal_footprint_bp_for(state), sample_level=0)
    pool_span_start, pool_span_end = chrom_wins[0][0], chrom_wins[-1][1]
    lookup_spans = [(pool_span_start, pool_span_end)]
    if any(w_lo <= start and w_hi >= end for w_lo, w_hi in chrom_wins) and (start, end) != (pool_span_start, pool_span_end):
        lookup_spans.append((start, end))
    src_reads, src_key = None, None
    for l_start, l_end in lookup_spans:
        src_reads, src_key = find_broad_cache_entry(
            state,
            src_id,
            chrom,
            l_start,
            l_end,
            False,
            (),
            time.time(),
            include_layer_qualities=False,
            infer_legacy_layers=bool(getattr(state, "infer_legacy_layers", True)),
            legacy_nuc_min_size=int(getattr(state, "legacy_nuc_min_size", 90)),
            min_footprints=cur_policy.min_footprints,
            load_token=src_token,
            hide_uncalled=bool(hide_uncalled),
        )
        if src_reads is not None and src_key is not None:
            break
    if src_reads is None or src_key is None:
        return None

    region_size = end - start
    if bins <= 0 or region_size <= 0:
        return ([], 0)
    bin_size = region_size / bins
    diff = [0] * (bins + 1)
    spanning = request_spanning()
    members = rec.members
    counted_reads = 0

    def _overlaps_pool(abs_lo: int, abs_hi: int) -> bool:
        for w_lo, w_hi in chrom_wins:
            if abs_lo < w_hi and abs_hi > w_lo:
                return True
        return False

    if isinstance(src_reads, PackedReads):
        display_index = getattr(src_reads, "_display_index", None)
        meta_list = display_index.metadata if display_index is not None else None
        if meta_list is None or len(meta_list) != len(src_reads):
            return None
        for meta in meta_list:
            qname = meta.get("id", "")
            if qname not in members:
                continue
            rs = meta.get("reference_start")
            re_ = meta.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                return None
            if re_ <= start or rs >= end or not _overlaps_pool(rs, re_):
                continue
            if spanning and not (rs <= start and re_ >= end):
                continue
            counted_reads += 1
            _add_interval_coverage(
                diff,
                region_start=start,
                bin_size=bin_size,
                bins=bins,
                interval_start=rs,
                interval_end=re_,
            )
    else:
        for r in src_reads:
            if r.get("id", "") not in members:
                continue
            rs, re_ = r.get("reference_start"), r.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                return None
            if re_ <= start or rs >= end or not _overlaps_pool(rs, re_):
                continue
            if spanning and not (rs <= start and re_ >= end):
                continue
            counted_reads += 1
            _add_interval_coverage(
                diff, region_start=start, bin_size=bin_size, bins=bins, interval_start=rs, interval_end=re_
            )

    cov = [0] * bins
    running = 0
    for i in range(bins):
        running += diff[i]
        cov[i] = running
    return (cov, counted_reads)


def _compute_native_coverage_with_pool_cache(
    state,
    datasets_to_query,
    *,
    chrom: str,
    start: int,
    end: int,
    bins: int,
    query_segments,
    circular: bool,
    contig_links,
    include_duplicates: bool,
    include_qcfail: bool,
    hide_uncalled: bool,
    strand: Optional[str],
) -> dict:
    if query_segments or circular or strand:
        return compute_binned_read_coverage(
            datasets_to_query,
            chrom,
            start,
            end,
            bins,
            bam_handle_getter=get_bam_handle,
            bigbed_handle_getter=get_bigbed_handle,
            query_segments=query_segments,
            circular=circular,
            contig_links=contig_links,
            include_duplicates=include_duplicates,
            include_qcfail=include_qcfail,
            hide_uncalled=hide_uncalled,
            strand=strand,
        )
    cached_parts: list[tuple[list[int], int]] = []
    fallback = []
    for ds in datasets_to_query:
        if getattr(ds, "is_unmaterialized_pool", None) and ds.is_unmaterialized_pool():
            cov_res = _cached_pool_binned_coverage(
                state,
                ds,
                chrom=chrom,
                start=start,
                end=end,
                bins=bins,
                include_duplicates=include_duplicates,
                include_qcfail=include_qcfail,
                hide_uncalled=hide_uncalled,
            )
            if cov_res is not None:
                cached_parts.append(cov_res)
                continue
        fallback.append(ds)
    if not cached_parts:
        return compute_binned_read_coverage(
            fallback,
            chrom,
            start,
            end,
            bins,
            bam_handle_getter=get_bam_handle,
            bigbed_handle_getter=get_bigbed_handle,
            query_segments=query_segments,
            circular=circular,
            contig_links=contig_links,
            include_duplicates=include_duplicates,
            include_qcfail=include_qcfail,
            hide_uncalled=hide_uncalled,
            strand=strand,
        )
    if fallback:
        base = compute_binned_read_coverage(
            fallback,
            chrom,
            start,
            end,
            bins,
            bam_handle_getter=get_bam_handle,
            bigbed_handle_getter=get_bigbed_handle,
            query_segments=query_segments,
            circular=circular,
            contig_links=contig_links,
            include_duplicates=include_duplicates,
            include_qcfail=include_qcfail,
            hide_uncalled=hide_uncalled,
            strand=strand,
        )
        total = list(base.get("coverage") or [0] * bins)
        total_reads = int(base.get("reads") or 0)
        for part, n_reads in cached_parts:
            total_reads += n_reads
            for i in range(min(len(total), len(part))):
                total[i] += part[i]
        return {**base, "coverage": total, "max": max(total) if total else 0, "reads": total_reads}
    total = [0] * bins
    total_reads = 0
    for part, n_reads in cached_parts:
        total_reads += n_reads
        for i in range(min(len(total), len(part))):
            total[i] += part[i]
    return {"coverage": total, "max": max(total) if total else 0, "warnings": [], "reads": total_reads}


def get_coverage_payload(
    state,
    *,
    chrom: str,
    start: int = 0,
    end: int,
    bins: int = 1000,
    dataset_id: Optional[str] = None,
    include_duplicates: bool = False,
    lift_hap: Optional[str] = None,
    lift_correspondence_only: bool = False,
    include_qcfail: bool = False,
    hide_uncalled: Optional[bool] = None,
    strand: Optional[str] = None,
) -> dict:
    from services.analysis_query import _resolve_hide_uncalled
    from services.read_strand import normalize_strand
    hide_uncalled = _resolve_hide_uncalled(hide_uncalled)
    # A DAF panel's strand: only its records count, as its read track shows only them (3.1.4 merge Codex #9).
    strand = normalize_strand(strand)
    original_chrom = chrom
    if str(chrom).startswith("meta:"):
        # A meta-locus contig: the depth of its view's reads (services/meta_locus_jobs), per bin.
        from services.meta_locus_jobs import meta_coverage
        return meta_coverage(state, chrom, int(start), int(end), min(bins, 4000), dataset_id,
                             include_duplicates=bool(include_duplicates))
    chrom = state.translate_chrom(chrom)
    bins = min(bins, 4000)
    from services.circular_genome import (
        circular_query_segments_for_region,
        circular_topology_token,
        is_circular_chrom,
    )

    query_segments = circular_query_segments_for_region(state, chrom, start, end)

    dataset_id = resolve_dataset_id(state, dataset_id) if dataset_id else None
    log_coverage_diagnostic(
        f"  [Coverage] Request: {original_chrom} (translated={chrom}):{start}-{end}, bins={bins}, dataset_id={dataset_id}"
    )

    if dataset_id:
        datasets_to_query = [state.get_dataset(dataset_id)]
        datasets_to_query = [d for d in datasets_to_query if d]
    else:
        datasets_to_query = [state.get_dataset(ds_id) for ds_id in state.dataset_order]
        datasets_to_query = [d for d in datasets_to_query if d]

    if not datasets_to_query:
        log_coverage_diagnostic(f"  [Coverage] No datasets found! dataset_order={state.dataset_order}")
        return {"coverage": [0] * bins, "max": 0}

    log_coverage_diagnostic(
        f"  [Coverage] Querying {len(datasets_to_query)} dataset(s): "
        f"{[(d.id, d.data_type, d.logical_paths() if hasattr(d, 'logical_paths') else d.paths) for d in datasets_to_query]}"
    )

    from services.plasmid_reconcile import contig_links as _contig_links
    links = {d.id: _contig_links(state, dataset_id=d.id) for d in datasets_to_query}
    _coverage_cache = _state_cache(state, "_coverage_payload_cache")
    # Topology too: an interior window has the same (no) query segments either
    # way, but a circular contig's coverage counts wrapped tails.
    from services.signal_evidence import read_call_key, signal_filter_key
    cache_key = (signal_filter_key(state), tuple(_source_identity(d) for d in datasets_to_query), lift_hap,
                 chrom, start, end, bins, bool(lift_correspondence_only),
                 tuple(query_segments or ()), circular_topology_token(state, chrom), bool(include_duplicates), bool(include_qcfail),
                 bool(hide_uncalled), strand,
                 tuple((d_id, tuple(sorted(l.items()))) for d_id, l in links.items() if l),
                 read_call_key())   # Min footprints, footprint quality and Spanning reads only (audit 63 B-M9)

    now = time.time()
    cached = _coverage_cache.get(cache_key)  # one lookup: another request may evict it meanwhile
    if cached is not None:
        cached_result, cached_time = cached
        if now - cached_time < _COVERAGE_CACHE_TTL:
            log_coverage_diagnostic(f"  [Coverage] Cache hit (age={now - cached_time:.0f}s)")
            return cached_result

    from services.lift.capability import is_lifted
    lifted = [d for d in datasets_to_query if is_lifted(d)]
    native = [d for d in datasets_to_query if not is_lifted(d)]
    if lifted:
        # Live-lift datasets: counted from their lifted rows, with correspondence for hatching
        # (services/lift/reads.lifted_coverage); native datasets in the same request add as reads.
        from services.lift.reads import lifted_coverage
        parts = []
        for dataset in lifted:
            rows, broad_key = (None, None) if lift_correspondence_only or include_duplicates or include_qcfail else _cached_lift_rows(
                state, dataset, chrom, start, end, now)
            parts.append(lifted_coverage(dataset, chrom, start, end, bins, lift_hap=lift_hap,
                                         include_duplicates=bool(include_duplicates), include_qcfail=bool(include_qcfail),
                                         hide_uncalled=bool(hide_uncalled), correspondence_only=bool(lift_correspondence_only), rows=rows,
                                         rows_start=broad_key[2] if broad_key else None))
        if lift_correspondence_only:
            result = {"coverage": None, "max": 0,
                      "live_lift": parts[0]["live_lift"] if len(parts) == 1 else {"datasets": [p["live_lift"] for p in parts]}}
            _coverage_cache[cache_key] = (result, now)
            return result
        result = (compute_binned_read_coverage(native, chrom, start, end, bins, bam_handle_getter=get_bam_handle,
                                               bigbed_handle_getter=get_bigbed_handle, query_segments=query_segments,
                                               circular=is_circular_chrom(state, chrom), contig_links=links,
                                               include_duplicates=bool(include_duplicates), include_qcfail=bool(include_qcfail),
                                               hide_uncalled=hide_uncalled, strand=strand)
                  if native else {"coverage": [0] * bins, "max": 0})
        total = [a + sum(p["coverage"][i] for p in parts) for i, a in enumerate(result["coverage"])]
        result = {**result, "coverage": total, "max": max(total) if total else 0,
                  "live_lift": parts[0]["live_lift"] if len(parts) == 1 else {"datasets": [p["live_lift"] for p in parts]}}
        _coverage_cache[cache_key] = (result, now)
        return result
    result = _compute_native_coverage_with_pool_cache(
        state,
        datasets_to_query,
        chrom=chrom,
        start=start,
        end=end,
        bins=bins,
        query_segments=query_segments,
        circular=is_circular_chrom(state, chrom),
        contig_links=links,
        include_duplicates=bool(include_duplicates),
        include_qcfail=bool(include_qcfail),
        hide_uncalled=hide_uncalled,
        strand=strand,
    )

    # Requests run in worker threads: evict without assuming no one else did.
    _coverage_cache[cache_key] = (result, now)
    from services.byte_cache import ByteCache
    while not isinstance(_coverage_cache, ByteCache) and len(_coverage_cache) > 50:
        try:
            _coverage_cache.pop(next(iter(_coverage_cache)), None)
        except (StopIteration, RuntimeError):  # emptied / resized by another request
            break

    return result


def _cached_lift_rows(state, dataset, chrom, start, end, now, *, annotations=False):
    """Reuse display geometry, regardless of its requested annotation groups.
    Match its load token to today's sources/lift key; a sampled display entry
    is usable too. Coverage needs bodies only. With annotations=True,
    inspection requires marks, all layers and default inference; its caller
    must still decode any records omitted by a sampled cache."""
    from services.read_quality_filters import active_quality_filters
    from services.working_sets import (find_broad_cache_entry, read_load_token, broad_cache_topology,
                                       broad_cache_legacy_layer_settings, broad_cache_min_footprints,
                                       _broad_cache_sync, effective_hide_uncalled)
    token = read_load_token(state, chrom)
    # Only entries loaded under this request's uncalled-read rule (Min footprints' "All reads" choice or not).
    hide_uncalled = effective_hide_uncalled(dataset, None)
    want_infer = bool(getattr(state, "infer_legacy_layers", True))
    want_nuc_min = int(getattr(state, "legacy_nuc_min_size", 90))
    want_qualities = bool(annotations and active_quality_filters(state))
    lock, _inflight = _broad_cache_sync(state)
    with lock:
        keys = list(getattr(state, "_broad_cache", {}))
    for key in reversed(keys):
        if key[:2] != (dataset.id, chrom):
            continue
        topology = broad_cache_topology(key)
        if topology[:len(token)] != token:
            continue
        infer, nuc_min = broad_cache_legacy_layer_settings(key)
        if annotations and (infer != want_infer or nuc_min != want_nuc_min or broad_cache_min_footprints(key)):
            continue
        rows, found = find_broad_cache_entry(state, dataset.id, chrom, start, end, annotations, None if annotations else (), now,
                                            include_layer_qualities=want_qualities, infer_legacy_layers=infer,
                                            legacy_nuc_min_size=nuc_min, min_footprints=broad_cache_min_footprints(key),
                                            load_token=topology, hide_uncalled=hide_uncalled)
        if rows is not None:
            return rows, found
    return None, None


def compile_regions_payload(state, req) -> dict:
    return compile_reads_from_regions(
        state,
        req.regions,
        req.dataset_ids,
        request_spanning() if req.spanning is None else bool(req.spanning),
        req.max_reads_per_region,
        req.anchor,
        req.target_width,
        req.sample_seed,
        req.include_deam_opportunities,
    )


def render_compiled_image_bytes(
    state,
    req,
    *,
    width: int = 2000,
    row_height: int = 3,
    max_reads: int = 500,
    show_mods: bool = False,
    show_fire: bool = False,
    sort_by: Optional[str] = None,
    title: Optional[str] = None,
) -> bytes:
    from render import render_axis_track, render_compact_reads_track, render_composite

    if not req.regions:
        raise ValueError("No regions")

    sample_seed = normalize_sample_seed(req.sample_seed)
    compiled = compile_reads_from_regions(
        state,
        req.regions,
        req.dataset_ids,
        request_spanning() if req.spanning is None else bool(req.spanning),
        req.max_reads_per_region,
        req.anchor,
        req.target_width,
        sample_seed,
        req.include_deam_opportunities,
    )
    if not compiled.get("success"):
        raise ValueError(compiled.get("message", "Compile failed"))

    all_reads = compiled["reads"]
    target_width = compiled["target_width"]
    if not all_reads:
        raise ValueError("No reads found in any region")

    if sort_by == "accessibility":
        all_reads = sort_reads_by_accessibility(all_reads)
    elif sort_by == "region":
        pass
    elif sort_by == "kmeans":
        try:
            compile_random_state = random_state_from_seed(sample_seed, "reads_compile", "kmeans")
            all_reads = sort_reads_by_kmeans(
                all_reads,
                target_width,
                n_clusters=5,
                random_state=compile_random_state,
            )
        except Exception as exc:
            _log_read_diagnostic(f"  Warning: clustering failed: {exc}")

    track_images = [("axis", render_axis_track(width, "compiled", 0, target_width))]

    img = render_compact_reads_track(
        all_reads,
        target_width,
        width=width,
        row_height=row_height,
        show_mods=show_mods,
        show_fire=show_fire,
        show_deam_opportunities=req.include_deam_opportunities,
        max_reads=max_reads,
    )
    if img is not None:
        track_images.append(("reads", img))

    composite = render_composite(
        track_images,
        title=title or f"Compiled: {len(req.regions)} regions, {len(all_reads)} reads",
        width=width,
    )

    buf = io.BytesIO()
    composite.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()
