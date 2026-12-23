"""Cluster pop-out creation, refresh (Follow mode), freeze, and session/undo restore (3.2).

Turns one or more clusters into first-class native BAM datasets backed by private indexed BAM subsets
(services/read_pools.py). Every creation batch is staged, materialized, and probed off-state before
atomic publication under one `state_lock` so cancellation, validation errors, or stale source datasets
leave the workspace untouched.
"""
from __future__ import annotations

import copy
import os
from typing import Any, Optional

from services.read_pools import (
    MAX_POPOUT_CREATED,
    MAX_POPOUT_MEMBERS,
    ReadPoolError,
    ReadPoolRecord,
    canonical_members,
    compute_source_fingerprints,
    ensure_pool_materialized,
    evict_unreferenced_artifact,
    get_pool_record,
    materialize_read_pool_bams,
    membership_digest,
    merge_windows,
    normalize_membership,
    normalize_mode,
    normalize_window,
    reconstruct_molecule_groups,
    register_pool_record,
    release_artifact_ref,
    release_pool,
    strip_admission_runtime,
)


def default_cluster_color(cluster_id: int) -> str:
    """Use the app's canonical color-blind-safe cluster palette (utils/colors.py)."""
    from utils.colors import cluster_color_hex

    return cluster_color_hex(int(cluster_id))


def _cluster_label_text(cluster_id: int, cluster_labels: Optional[dict[str, str]] = None) -> str:
    if cluster_labels:
        named = cluster_labels.get(str(cluster_id))
        if named and str(named).strip():
            return str(named).strip()
    if cluster_id == -1:
        return "Unassigned"
    return f"Cluster {cluster_id}"


def build_popout_label(
    source_label: str,
    cluster_ids: list[int],
    existing_labels: set[str],
    cluster_labels: Optional[dict[str, str]] = None,
    explicit_label: Optional[str] = None,
) -> str:
    if explicit_label and explicit_label.strip():
        base = explicit_label.strip()
    elif len(cluster_ids) == 1:
        base = f"{source_label} · {_cluster_label_text(cluster_ids[0], cluster_labels)}"
    else:
        names = [
            cluster_labels.get(str(cid), str(cid)) if cluster_labels else ("Unassigned" if cid == -1 else str(cid))
            for cid in cluster_ids
        ]
        if cluster_labels and any(str(cid) in cluster_labels for cid in cluster_ids):
            base = f"{source_label} · {' + '.join(names)}"
        else:
            base = f"{source_label} · Clusters {' + '.join(names)}"
    if base not in existing_labels:
        existing_labels.add(base)
        return base
    idx = 2
    while f"{base} ({idx})" in existing_labels:
        idx += 1
    unique = f"{base} ({idx})"
    existing_labels.add(unique)
    return unique


def _validate_follow_acyclic(
    state: Any,
    dataset_id: Optional[str],
    source_dataset_id: Optional[str],
    mode: str,
    *,
    pending_entries: Optional[list[dict[str, Any]]] = None,
) -> None:
    """Reject self-cycles and multi-hop circular Follow dependencies across existing + pending datasets."""
    if mode != "follow" or not source_dataset_id:
        return
    if dataset_id and source_dataset_id == dataset_id:
        raise ReadPoolError("Circular Follow cluster dependency detected (dataset follows itself).", status_code=400)

    # Build Follow parent map from live state + any pending session entries.
    parent_of: dict[str, str] = {}
    for did, ds in getattr(state, "datasets", {}).items():
        pool = getattr(ds, "read_pool", None)
        if isinstance(pool, dict) and pool.get("mode") == "follow" and pool.get("source_dataset_id"):
            parent_of[str(did)] = str(pool["source_dataset_id"])
    for entry in (pending_entries or []):
        if not isinstance(entry, dict):
            continue
        eid = entry.get("id")
        epool = entry.get("read_pool")
        if eid and isinstance(epool, dict) and epool.get("mode") == "follow" and epool.get("source_dataset_id"):
            parent_of[str(eid)] = str(epool["source_dataset_id"])
    if dataset_id:
        parent_of[str(dataset_id)] = str(source_dataset_id)

    visited = {str(dataset_id)} if dataset_id else set()
    cur: Optional[str] = str(source_dataset_id)
    while cur:
        if cur in visited:
            raise ReadPoolError("Circular Follow cluster dependency detected.", status_code=400)
        visited.add(cur)
        cur = parent_of.get(cur)


def _validate_source_capability(state: Any, source: Any, origin: dict[str, Any], mode: str) -> None:
    if origin["chrom"].startswith("meta:"):
        raise ReadPoolError(
            "Meta-locus virtual views cannot be popped out as cluster datasets yet "
            "(site-level molecule identity requires a meta-locus adapter).",
            status_code=400,
        )
    dtype = getattr(source, "data_type", None)
    if dtype == "bam_livelift" or getattr(source, "live_lift", None) is not None:
        raise ReadPoolError(
            f"{source.label} is a live-lift dataset; cluster pop-outs currently support native BAM datasets only.",
            status_code=409,
        )
    if getattr(source, "alt_allele", None) is not None:
        raise ReadPoolError(
            f"{source.label} is an alternate-allele synthetic contig dataset; cluster pop-outs currently support native BAM datasets only.",
            status_code=400,
        )
    if dtype != "bam":
        raise ReadPoolError(
            f"{source.label} ({dtype or 'unknown'}) is not a native BAM dataset; cluster pop-outs require BAM alignments.",
            status_code=400,
        )
    if not (source.logical_paths() if hasattr(source, "logical_paths") else getattr(source, "paths", None)):
        raise ReadPoolError(f"{source.label} has no BAM files.", status_code=400)
    _validate_follow_acyclic(state, None, source.id, mode)


def _resolve_source_origin(state: Any, source: Any, raw_origin: Optional[dict[str, Any]]) -> dict[str, Any]:
    if raw_origin and raw_origin.get("chrom") and raw_origin.get("end") is not None:
        return normalize_window(raw_origin)
    stored_model = getattr(source, "cluster_model", None)
    if isinstance(stored_model, dict) and stored_model.get("chrom") and stored_model.get("end") is not None:
        return normalize_window({
            "chrom": stored_model["chrom"],
            "start": stored_model.get("start", 0),
            "end": stored_model["end"],
        })
    peaks = getattr(source, "cluster_peak_regions", None) or []
    chrom = None
    if peaks and isinstance(peaks[0], dict) and peaks[0].get("chrom"):
        chrom = str(peaks[0]["chrom"])
    if not chrom:
        chrom = state.chroms[0].name if getattr(state, "chroms", None) else ""
    if peaks:
        starts = [int(p["start"]) for p in peaks if isinstance(p, dict) and p.get("start") is not None]
        ends = [int(p["end"]) for p in peaks if isinstance(p, dict) and p.get("end") is not None]
        if starts and ends and chrom:
            return normalize_window({"chrom": chrom, "start": min(starts), "end": max(ends)})
    raise ReadPoolError("Pop-out requires an origin genomic window (chrom, start, end).")


def _fitted_region_from(origin: dict[str, Any], fit_model: Optional[dict[str, Any]], source: Any) -> dict[str, Any]:
    peaks = (fit_model or {}).get("peak_regions") or getattr(source, "cluster_peak_regions", None) or []
    valid = [
        p for p in peaks
        if isinstance(p, dict) and p.get("start") is not None and p.get("end") is not None
        and (not p.get("chrom") or str(p.get("chrom")) == origin["chrom"])
    ]
    if not valid:
        return dict(origin)
    lo = min(int(p["start"]) for p in valid)
    hi = max(int(p["end"]) for p in valid)
    if hi <= lo:
        return dict(origin)
    return {"chrom": origin["chrom"], "start": max(0, lo), "end": hi}


def _scope_filter_ids(
    ids: list[str],
    *,
    read_ids: Optional[list[str]] = None,
    exclude_read_ids: Optional[list[str]] = None,
    allowed_parent_members: Optional[frozenset[str]] = None,
) -> list[str]:
    from services.read_selection import base_read_id

    if not ids:
        return []
    keep_exact = set(read_ids) if read_ids is not None else None
    gone_exact = set(exclude_read_ids) if exclude_read_ids else set()

    out: list[str] = []
    for rid in ids:
        srid = str(rid)
        base = base_read_id(srid)
        if gone_exact and (srid in gone_exact or (base != srid and base in gone_exact)):
            continue
        if keep_exact is not None and not (srid in keep_exact or (base != srid and base in keep_exact)):
            continue
        if allowed_parent_members is not None and srid not in allowed_parent_members:
            continue
        out.append(srid)
    return canonical_members(out)


def _scope_filter_assignments(
    assignments: dict[str, int],
    *,
    read_ids: Optional[list[str]] = None,
    exclude_read_ids: Optional[list[str]] = None,
) -> dict[str, int]:
    from services.read_selection import base_read_id

    if not assignments:
        return {}
    keep_exact = set(read_ids) if read_ids is not None else None
    gone_exact = set(exclude_read_ids) if exclude_read_ids else set()

    out: dict[str, int] = {}
    for rid, cid in assignments.items():
        srid = str(rid)
        base = base_read_id(srid)
        # Exact identity first: hiding `wt_xonly_00` must never hide sibling `wt_xonly_01` that shares a
        # stripped prefix; hiding bare QNAME `m` still hides segment placement `m_1`.
        if gone_exact and (srid in gone_exact or (base != srid and base in gone_exact)):
            continue
        if keep_exact is not None and not (srid in keep_exact or (base != srid and base in keep_exact)):
            continue
        out[srid] = int(cid)
    return out


def _intersect_read_ids(
    req_read_ids: Optional[list[str]],
    notebook_read_filter: Optional[list[str]],
) -> Optional[list[str]]:
    if notebook_read_filter is None:
        return list(req_read_ids) if req_read_ids is not None else None
    nb_set = {str(r) for r in notebook_read_filter}
    if req_read_ids is None:
        return sorted(nb_set)
    return [str(r) for r in req_read_ids if str(r) in nb_set]


def _source_fit_is_sampled(source: Any) -> bool:
    if getattr(source, "cluster_fit_sampled", False):
        return True
    prep = getattr(source, "cluster_preparation_sampling", None)
    if not isinstance(prep, dict):
        return False
    if prep.get("method") in ("displayed_reads_v1", "displayed_only_v1"):
        return True
    try:
        return int(prep.get("total_alignments") or 0) > int(prep.get("selected_names") or 0)
    except (TypeError, ValueError):
        return False


def _source_has_published_refill(source: Any) -> bool:
    pair = getattr(source, "cluster_refill_added", None)
    if not isinstance(pair, tuple) or len(pair) != 2:
        return False
    written, added = pair
    return written is getattr(source, "cluster_assignments", None) and bool(added)


def _run_server_popout_refill(
    state: Any,
    source: Any,
    fit_model: Optional[dict[str, Any]],
    origin: dict[str, Any],
    *,
    read_ids: Optional[list[str]] = None,
    exclude_read_ids: Optional[list[str]] = None,
    strand: Optional[str] = None,
    label_space: Optional[str] = None,
) -> Optional[dict[str, int]]:
    """Run or reuse the cached working-set refill assignment pass for a pop-out source."""
    from models.requests import AssignToClustersRequest, ClusterViewport, PeakRegion
    from services.clustering_endpoint import run_assign_to_clusters_endpoint
    from services.dynamic_clustering import DEFAULT_REFILL_MAX_DISTANCE
    from services.read_policy import ReadPolicy

    model = fit_model if isinstance(fit_model, dict) else (getattr(source, "cluster_model", None) or {})
    patterns = model.get("patterns") or {}
    centroids = model.get("centroids") or {}
    peaks_raw = model.get("peak_regions") or getattr(source, "cluster_peak_regions", None) or []
    if not peaks_raw or (not patterns and not centroids):
        return None
    peaks = [
        PeakRegion(
            start=int(p["start"]),
            end=int(p["end"]),
            mode=str(p.get("mode") or "accessibility"),
        )
        for p in peaks_raw
        if isinstance(p, dict) and p.get("start") is not None and p.get("end") is not None
    ]
    if not peaks:
        return None
    policy = ReadPolicy.capture(state)
    feature_settings = model.get("feature_settings") or getattr(source, "cluster_feature_settings", None) or {}
    metric_cohort = model.get("metric_cohort") or feature_settings.get("metric_cohort")
    req = AssignToClustersRequest(
        peak_regions=peaks,
        cluster_patterns=patterns if patterns else {},
        cluster_centroids=centroids if centroids else None,
        cluster_peak_widths=model.get("peak_widths"),
        dataset_ids=[source.id],
        viewports=[
            ClusterViewport(
                dataset_id=source.id,
                result_key=source.id,
                chrom=origin["chrom"],
                start=int(origin["start"]),
                end=int(origin["end"]),
                read_ids=read_ids,
                exclude_read_ids=exclude_read_ids,
                strand=strand,
            )
        ],
        overlap_mode=str(model.get("overlap_mode") or "aggressive"),
        max_distance=float(
            model.get("max_distance") if model.get("max_distance") is not None else DEFAULT_REFILL_MAX_DISTANCE
        ),
        subnucleosomal_threshold=int(
            model.get("subnucleosomal_threshold")
            or feature_settings.get("subnucleosomal_threshold")
            or 90
        ),
        accessibility_threshold=float(
            model.get("accessibility_threshold")
            if model.get("accessibility_threshold") is not None
            else 0.5
        ),
        cluster_feature_rules=model.get("feature_rules") or feature_settings.get("cluster_feature_rules") or [],
        cluster_metric_cohort=metric_cohort,
        sample_seed=model.get("sample_seed") or feature_settings.get("sample_seed"),
        label_space=label_space,
        publish=False,
    )
    res = run_assign_to_clusters_endpoint(
        state=state,
        req=req,
        chrom=origin["chrom"],
        start=int(origin["start"]),
        end=int(origin["end"]),
        spanning=policy.spanning,
        publish=False,
    )
    assigned = ((res.get("results") or {}).get(source.id) or {}).get("assignments") or {}
    return {str(k): int(v) for k, v in assigned.items()}


def _try_validate_pool_from_source_cache(
    state: Any,
    source: Any,
    origin: dict[str, Any],
    chosen: list[str],
    policy: Any,
    native_paths: list[str],
) -> Optional[dict[str, Any]]:
    """Validate pop-out membership directly against the source's warm unsampled broad cache.

    Returns a materialization-equivalent descriptor when strict ReadPolicy/geometry parity holds
    so pop-out creation completes in milliseconds and private BAM creation can happen lazily.
    Returns None whenever exact parity cannot be proven (falling back to synchronous BAM build).
    """
    import time
    from services.circular_genome import is_circular_chrom
    from services.compact_read_loader import short_terminal_footprint_bp_for
    from services.packed_reads import PackedReads, compact_read_bounds
    from services.read_selection import base_read_id
    from services.signal_evidence import given_max_terminal_gap
    from services.working_sets import find_broad_cache_entry, read_load_token

    if len(native_paths) != 1 or not chosen:
        return None
    if getattr(source, "molecule_groups", None) or getattr(source, "derived_layers", None):
        return None
    chrom = state.translate_chrom(origin["chrom"])
    if is_circular_chrom(state, chrom):
        return None
    # Ensure the broad cache applied the exact same terminal-gap membership cutoff as ReadPolicy.
    if policy.max_terminal_gap > 0 and given_max_terminal_gap() != policy.max_terminal_gap:
        return None
    # Only validate when source is a native dataset with a warm unsampled broad cache covering origin.
    if get_pool_record(state, source.id) is not None:
        return None
    tbp = short_terminal_footprint_bp_for(state)
    src_token = read_load_token(state, chrom, tbp, sample_level=0)
    src_reads, src_key = find_broad_cache_entry(
        state,
        source.id,
        chrom,
        int(origin["start"]),
        int(origin["end"]),
        False,
        (),
        time.time(),
        include_layer_qualities=False,
        infer_legacy_layers=bool(getattr(state, "infer_legacy_layers", True)),
        legacy_nuc_min_size=int(getattr(state, "legacy_nuc_min_size", 90)),
        min_footprints=int(policy.min_footprints or 0),
        load_token=src_token,
        hide_uncalled=bool(policy.hide_uncalled),
    )
    if src_reads is None or src_key is None:
        return None

    chosen_set = set(chosen)
    src_bc_start = int(src_key[2])
    win_start = int(origin["start"])
    win_end = int(origin["end"])
    spanning = bool(policy.spanning)
    all_src_ids: set[str] = set()
    count_in_origin = 0
    matched: list[str] = []

    if isinstance(src_reads, PackedReads):
        display_index = getattr(src_reads, "_display_index", None)
        meta_list = display_index.metadata if display_index is not None else None
        if meta_list is None or len(meta_list) != len(src_reads):
            return None
        for meta in meta_list:
            qname = meta.get("id", "")
            rs = meta.get("reference_start")
            re_ = meta.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                # Require exact BAM alignment coordinates (never visible display bounds) for parity.
                return None
            if re_ <= win_start or rs >= win_end:
                continue
            if spanning and not (rs <= win_start and re_ >= win_end):
                continue
            count_in_origin += 1
            all_src_ids.add(qname)
            if qname in chosen_set:
                matched.append(qname)
    else:
        for r in src_reads:
            qname = r.get("id", "")
            rs, re_ = r.get("reference_start"), r.get("reference_end")
            if not (isinstance(rs, int) and isinstance(re_, int) and re_ > rs):
                return None
            if re_ <= win_start or rs >= win_end:
                continue
            if spanning and not (rs <= win_start and re_ >= win_end):
                continue
            count_in_origin += 1
            all_src_ids.add(qname)
            if qname in chosen_set:
                matched.append(qname)

    # Segment-level duplicate-QNAME disambiguation (H1/H10) uses exact BAM occurrence order.
    # Only use the lazy fast path when every read overlapping origin has a unique exact QNAME
    # and no synthetic _N sibling collision exists.
    if len(all_src_ids) != count_in_origin:
        return None
    for rid in all_src_ids:
        b = base_read_id(rid)
        if b != rid and b in all_src_ids:
            return None
    for m in chosen_set:
        if m not in all_src_ids:
            b = base_read_id(m)
            if b != m and b in all_src_ids:
                return None

    actual_members = canonical_members(matched)
    if not actual_members:
        return None
    return {
        "lazy": True,
        "exact_qname_only": True,
        "dir": "",
        "paths": [],
        "artifact_key": "",
        "library_indices": [0],
        "matched_members": actual_members,
        "membership_digest": membership_digest(actual_members),
        "windows": [dict(origin)],
        "molecule_groups": [],
    }


def _resolve_assignments_for_source(
    state: Any,
    source: Any,
    spec: dict[str, Any],
    *,
    origin: dict[str, Any],
    fit_model: Optional[dict[str, Any]] = None,
    membership_policy: str = "current",
    notebook_read_filter: Optional[list[str]] = None,
) -> tuple[dict[str, int], dict[str, int]]:
    """Return ``(current_assignments, fit_assignments)`` scoped by panel/request/notebook filters."""
    from services.clustering_endpoint import fit_assignments as server_fit_assignments

    prep_info = getattr(source, "cluster_preparation_sampling", None)
    source_is_preview = bool(getattr(source, "cluster_is_preview", False)) or (
        isinstance(prep_info, dict) and prep_info.get("method") == "displayed_reads_v1"
    )
    if not spec.get("allow_preview") and source_is_preview:
        raise ReadPoolError(
            f"{source.label} only has a preview clustering fit (displayed reads); finish full clustering before popping out.",
            status_code=409,
        )

    explicit_current = spec.get("assignments")
    explicit_fit = spec.get("fit_assignments")
    if isinstance(explicit_current, dict):
        raw_current = {str(k): int(v) for k, v in explicit_current.items()}
        raw_fit = (
            {str(k): int(v) for k, v in explicit_fit.items()}
            if isinstance(explicit_fit, dict)
            else dict(raw_current)
        )
    else:
        raw_current = {str(k): int(v) for k, v in (getattr(source, "cluster_assignments", None) or {}).items()}
        raw_fit = (
            {str(k): int(v) for k, v in explicit_fit.items()}
            if isinstance(explicit_fit, dict)
            else {str(k): int(v) for k, v in (server_fit_assignments(source) or {}).items()}
        )

    req_read_ids = _intersect_read_ids(spec.get("read_ids"), notebook_read_filter)
    exclude_ids = spec.get("exclude_read_ids")

    # When current membership is requested on a sampled fit (or caller explicitly requested server refill
    # resolution), ALWAYS run/reuse the cached refill pass for the exact current scope so pop-outs never
    # collapse to the sampled fit, displayed subset, or a stale previously-published refill.
    need_server_refill = (
        membership_policy == "current"
        and (
            bool(spec.get("resolve_refill"))
            or (
                not isinstance(explicit_current, dict)
                and _source_fit_is_sampled(source)
            )
        )
    )
    if need_server_refill:
        refill_map = _run_server_popout_refill(
            state,
            source,
            fit_model,
            origin,
            read_ids=req_read_ids,
            exclude_read_ids=exclude_ids,
            strand=spec.get("strand"),
            label_space=spec.get("label_space") or getattr(source, "cluster_fit_id", None),
        )
        if refill_map is None:
            raise ReadPoolError(
                f"Could not resolve full cluster refill for {source.label}; re-cluster or choose fit-only membership.",
                status_code=409,
            )
        # Match frontend mergeRefill exactly: every working-set read takes its fitted label if fitted,
        # otherwise its refill-assigned label (never unioning out-of-scope fitted reads absent from refill).
        raw_current = {
            rid: (raw_fit[rid] if rid in raw_fit else cid)
            for rid, cid in refill_map.items()
        }

    scoped_current = _scope_filter_assignments(raw_current, read_ids=req_read_ids, exclude_read_ids=exclude_ids)
    scoped_fit = _scope_filter_assignments(raw_fit, read_ids=req_read_ids, exclude_read_ids=exclude_ids)
    return scoped_current, scoped_fit


def _pool_dataset_id(source_id: str, cluster_ids: list[int], digest: str) -> str:
    tag = "_".join("u" if c < 0 else str(c) for c in cluster_ids[:3])
    short = digest[:8]
    return f"pool_{source_id}_c{tag}_{short}"


def _native_source_paths(state: Any, source: Any) -> tuple[list[str], list[list[str]]]:
    """Flatten derived pop-out source paths and portable molecule-group mappings to the underlying native BAMs."""
    parent_rec = get_pool_record(state, source.id)
    if parent_rec is not None:
        return list(parent_rec.source_paths), [list(g) for g in parent_rec.source_molecule_groups]
    raw_groups = [[str(p), str(g)] for p, g in (getattr(source, "molecule_groups", []) or []) if p and g]
    return list(source.paths), raw_groups


def _inherit_source_metadata(
    source: Any,
    child: Any,
    *,
    remapped_groups: Optional[list] = None,
    portable_groups: Optional[list] = None,
) -> None:
    if remapped_groups:
        child.molecule_groups = [list(item) for item in remapped_groups]
    if portable_groups:
        child._portable_molecule_groups = [list(item) for item in portable_groups]
    if source is None:
        return
    meta = getattr(source, "chemistry_metadata", None) or {}
    if meta.get("source") in ("user", "manual", "user-selection") and getattr(source, "consensus_chemistry", None):
        child.consensus_chemistry = source.consensus_chemistry
        child.chemistry_metadata = copy.deepcopy(meta)
    if getattr(source, "joint_dedup", "off") != "off":
        child.joint_dedup = source.joint_dedup


def _panel_genome_key_for(state: Any, dataset_id: Optional[str]) -> Optional[str]:
    if not dataset_id:
        return None
    try:
        from services import panel_genomes
        return panel_genomes.dataset_genome(state, dataset_id)
    except Exception:
        return None


def _assign_panel_genome_if_present(state: Any, child_id: str, genome_key: Optional[str]) -> None:
    if not genome_key:
        return
    from services import panel_genomes
    with panel_genomes._LOCK:
        if genome_key in panel_genomes.contexts(state):
            panel_genomes.assignments(state)[child_id] = genome_key


def _current_fit_revision(source: Any) -> Optional[str]:
    return getattr(source, "cluster_fit_revision", None) or getattr(source, "cluster_fit_id", None)


def _format_pool_summary(ds: Any, rec: ReadPoolRecord) -> dict[str, Any]:
    return {
        "dataset_id": ds.id,
        "label": ds.label,
        "color": ds.color,
        "count": ds.read_pool["count"],
        "fit_count": ds.read_pool["fit_count"],
        "refill_count": ds.read_pool["refill_count"],
        "membership_digest": ds.read_pool["membership_digest"],
        "read_pool": copy.deepcopy(ds.read_pool),
        # Authoritative materialized membership & provenance for Undo/Redo and parity clients (M3).
        "members": sorted(rec.members),
        "starting_members": sorted(rec.starting_members),
        "fit_members": sorted(rec.fit_members),
        "windows": [dict(w) for w in rec.windows],
        "admissions": strip_admission_runtime(rec.admissions),
        "source_policy": dict(rec.source_policy),
        "source_fingerprints": [
            {"path": p, **dict(fp)} for p, fp in sorted(rec.source_fingerprints.items())
        ],
    }


def pop_out_clusters_for_request(
    state: Any,
    req: Any,
    *,
    jupyter_state: Any = None,
) -> dict[str, Any]:
    """Validate, materialize, probe off-state, and atomically register one or more cluster pop-out datasets."""
    from services.dataset_generation import dataset_generation
    from services.dataset_registration import (
        DATASET_COLORS,
        _reserved,
        build_chrom_map,
        prepare_lazy_read_pool_dataset,
        prepare_read_pool_dataset,
        unique_dataset_id,
    )
    from services.file_handles import release_dataset_handles
    from services.genome_loading import state_lock
    from services.plasmid_reconcile import contig_links as get_contig_links
    from services.read_policy import ReadPolicy

    raw_sources = req.sources if hasattr(req, "sources") else (req.get("sources") if isinstance(req, dict) else [])
    if not raw_sources:
        raise ReadPoolError("At least one source cluster selection is required.")

    # Enforce hard server caps independently of request parameters; callers may only lower them (M9).
    req_max_created = getattr(req, "max_created", None)
    req_max_members = getattr(req, "max_members", None)
    max_created = min(MAX_POPOUT_CREATED, int(req_max_created)) if req_max_created is not None else MAX_POPOUT_CREATED
    max_members = min(MAX_POPOUT_MEMBERS, int(req_max_members)) if req_max_members is not None else MAX_POPOUT_MEMBERS
    if max_created < 1:
        max_created = 1
    if max_members < 1:
        max_members = 1

    policy = ReadPolicy.capture(state)
    existing_labels = {str(ds.label or ds.id) for ds in getattr(state, "datasets", {}).values()}
    captured_sources: dict[str, tuple[Any, int]] = {}
    staged: list[dict[str, Any]] = []
    built_artifacts: list[tuple[str, str]] = []

    nb_filters = getattr(jupyter_state, "read_filter", None) if jupyter_state is not None else None
    nb_filter_map = nb_filters if isinstance(nb_filters, dict) else {}

    planned_count = 0
    try:
        for item in raw_sources:
            spec = item.model_dump() if hasattr(item, "model_dump") else dict(item)
            src_id = state.resolve_dataset_id(spec.get("source_dataset_id"))
            if not src_id or src_id not in state.datasets:
                raise ReadPoolError(f"Source dataset not found: {spec.get('source_dataset_id')!r}", status_code=404)
            source = state.datasets[src_id]
            mode = normalize_mode(spec.get("mode"))
            membership_policy = normalize_membership(spec.get("membership"))
            combine = str(spec.get("combine") or "union").strip().lower()
            if combine not in ("union", "separate"):
                raise ReadPoolError(f"Unsupported combine option {combine!r}; expected 'union' or 'separate'.")
            cluster_ids_raw = spec.get("cluster_ids") or []
            cluster_ids = sorted({int(c) for c in cluster_ids_raw})
            if not cluster_ids:
                raise ReadPoolError(f"Select at least one cluster to pop out from {source.label}.")

            origin = _resolve_source_origin(state, source, spec.get("origin"))
            _validate_source_capability(state, source, origin, mode)
            captured_sources[src_id] = (source, dataset_generation(state, src_id))

            fit_model = spec.get("fit_model")
            if fit_model is None:
                stored_model = getattr(source, "cluster_model", None)
                if isinstance(stored_model, dict):
                    fit_model = copy.deepcopy(stored_model)
                elif getattr(source, "cluster_peak_regions", None):
                    elem_info = getattr(source, "cluster_element_info", None) or {}
                    fit_model = {
                        "patterns": elem_info.get("cluster_patterns") or {},
                        "peak_regions": list(source.cluster_peak_regions or []),
                        "feature_settings": dict(getattr(source, "cluster_feature_settings", None) or {}),
                    }

            nb_filter = nb_filter_map.get(src_id)
            scoped_current, scoped_fit = _resolve_assignments_for_source(
                state,
                source,
                spec,
                origin=origin,
                fit_model=fit_model,
                membership_policy=membership_policy,
                notebook_read_filter=nb_filter,
            )
            if not scoped_current and not scoped_fit:
                raise ReadPoolError(f"{source.label} has no cluster assignments to pop out.")

            groups = [[cid] for cid in cluster_ids] if combine == "separate" else [list(cluster_ids)]
            planned_count += len(groups)
            if planned_count > max_created:
                raise ReadPoolError(
                    f"Pop-out would create {planned_count} datasets; limit is {max_created} at a time."
                )

            source_dict = source.to_dict()
            source_identity = source_dict["source_identity"]
            native_paths, src_mol_groups = _native_source_paths(state, source)
            parent_rec = get_pool_record(state, source.id)
            source_fps = compute_source_fingerprints(native_paths)
            links = get_contig_links(state)
            panel_genome_key = _panel_genome_key_for(state, src_id)
            source_strand = spec.get("strand")
            fitted_region = _fitted_region_from(origin, fit_model, source)
            cluster_labels = spec.get("cluster_labels") or {}
            explicit_labels = spec.get("labels") or []
            explicit_colors = spec.get("colors") or []
            source_label = str(spec.get("source_label") or source.label or src_id)

            for idx, group_cids in enumerate(groups):
                cid_set = set(group_cids)
                fit_mems = canonical_members(rid for rid, c in scoped_fit.items() if c in cid_set)
                cur_mems = canonical_members(rid for rid, c in scoped_current.items() if c in cid_set)
                # Never silently substitute fit_mems when current membership is requested and empty (M2).
                chosen = fit_mems if membership_policy == "fit" else cur_mems
                if parent_rec is not None:
                    chosen = [r for r in chosen if r in parent_rec.members]
                    fit_mems = [r for r in fit_mems if r in parent_rec.members]
                if not chosen:
                    label_hint = ", ".join(_cluster_label_text(c, cluster_labels) for c in group_cids)
                    raise ReadPoolError(f"No eligible reads in {source_label} ({label_hint}) after applying panel filters.")
                if len(chosen) > max_members:
                    raise ReadPoolError(
                        f"Cluster selection has {len(chosen):,} reads; limit is {max_members:,}."
                    )

                initial_admission = [{
                    "members": chosen,
                    "windows": [origin],
                    "policy": policy.as_dict(),
                }]
                mat = _try_validate_pool_from_source_cache(
                    state, source, origin, chosen, policy, native_paths
                )
                if mat is None:
                    mat = materialize_read_pool_bams(
                        state,
                        native_paths,
                        [origin],
                        chosen,
                        policy=policy,
                        contig_links=links,
                        source_molecule_groups=src_mol_groups,
                        admissions=initial_admission,
                        retain_ref=True,
                    )
                    built_artifacts.append((mat["artifact_key"], mat["dir"]))
                matched = mat["matched_members"]
                matched_set = frozenset(matched)
                fit_set = frozenset(r for r in fit_mems if r in matched_set)
                refill_count = len(matched_set - fit_set)
                digest = mat["membership_digest"]
                explicit_lbl = explicit_labels[idx] if idx < len(explicit_labels) else None
                label = build_popout_label(source_label, group_cids, existing_labels, cluster_labels, explicit_lbl)
                color = (
                    explicit_colors[idx]
                    if idx < len(explicit_colors) and explicit_colors[idx]
                    else default_cluster_color(group_cids[0])
                )
                swatches = [default_cluster_color(c) for c in group_cids]
                fit_id = spec.get("fit_id") or getattr(source, "cluster_fit_id", None)
                fit_revision = _current_fit_revision(source)
                final_admissions = [{
                    "members": list(matched),
                    "windows": [dict(origin)],
                    "policy": policy.as_dict(),
                }]
                metadata = {
                    "version": 1,
                    "kind": "cluster",
                    "source_dataset_id": src_id,
                    "source_panel_id": spec.get("source_panel_id"),
                    "source_identity": source_identity,
                    "source_paths": list(native_paths),
                    "library_indices": list(mat["library_indices"]),
                    "origin": dict(origin),
                    "fitted_region": dict(fitted_region),
                    "fit_id": fit_id,
                    "fit_revision": fit_revision,
                    "label_space": spec.get("label_space"),
                    "strand": source_strand,
                    "panel_genome_key": panel_genome_key,
                    "cluster_ids": list(group_cids),
                    "mode": mode,
                    "membership": membership_policy,
                    "membership_digest": digest,
                    "generation": 1,
                    "count": len(matched),
                    "fit_count": len(fit_set),
                    "refill_count": refill_count,
                    "windows": [dict(w) for w in mat["windows"]],
                    "follow_status": "active" if mode == "follow" else "frozen",
                    "follow_pause_reason": None,
                    "fit_model": copy.deepcopy(fit_model) if isinstance(fit_model, dict) else None,
                    "swatches": swatches,
                }
                staged.append({
                    "source_id": src_id,
                    "source": source,
                    "dataset_id_hint": _pool_dataset_id(src_id, group_cids, digest),
                    "label": label,
                    "color": color,
                    "metadata": metadata,
                    "members": matched_set,
                    "starting_members": matched_set,
                    "fit_members": fit_set,
                    "windows": [dict(w) for w in mat["windows"]],
                    "admissions": final_admissions,
                    "source_paths": list(native_paths),
                    "source_fingerprints": source_fps,
                    "source_molecule_groups": [list(g) for g in src_mol_groups],
                    "panel_genome_key": panel_genome_key,
                    "materialized": mat,
                    "policy_dict": policy.as_dict(),
                    "source_generation": captured_sources[src_id][1],
                })

        # Phase 2: Reserve unique IDs, probe all Dataset objects off-state, then commit atomically under ONE state_lock (H5).
        from services.popout_tree import record_popout_batch_locked, tree_node_ids_locked
        lock = state_lock(state)
        reserved_ids: list[str] = []
        prepared: list[tuple[dict[str, Any], Any, Any]] = []
        with lock:
            taken = {
                **state.datasets,
                **dict.fromkeys(_reserved(state)),
                **dict.fromkeys(tree_node_ids_locked(state)),
            }
            for entry in staged:
                did = unique_dataset_id(entry["dataset_id_hint"], taken)
                taken[did] = True
                _reserved(state).add(did)
                reserved_ids.append(did)
                entry["dataset_id"] = did

        try:
            need_chroms = not bool(state.chroms)
            for idx, entry in enumerate(staged):
                mat = entry["materialized"]

                def _configure(ds, _entry=entry, _mat=mat):
                    ds.color = _entry["color"]
                    ds.read_pool = copy.deepcopy(_entry["metadata"])
                    _inherit_source_metadata(
                        _entry["source"],
                        ds,
                        remapped_groups=_mat.get("molecule_groups"),
                        portable_groups=_entry["source_molecule_groups"],
                    )

                if mat.get("lazy") and not (need_chroms and idx == 0):
                    ds_obj = prepare_lazy_read_pool_dataset(
                        entry["dataset_id"],
                        entry["source"],
                        label=entry["label"],
                        configure=_configure,
                    )
                    chroms = None
                else:
                    if mat.get("lazy"):
                        # Rare path when workspace has no chromosomes loaded yet: materialize now.
                        mat = materialize_read_pool_bams(
                            state,
                            entry["source_paths"],
                            entry["windows"],
                            sorted(entry["members"]),
                            policy=policy,
                            contig_links=get_contig_links(state),
                            source_molecule_groups=entry["source_molecule_groups"],
                            admissions=entry["admissions"],
                            retain_ref=True,
                        )
                        entry["materialized"] = mat
                        built_artifacts.append((mat["artifact_key"], mat["dir"]))
                    mat_paths = mat["paths"]
                    path_arg = mat_paths if len(mat_paths) > 1 else mat_paths[0]
                    ds_obj, chroms = prepare_read_pool_dataset(
                        entry["dataset_id"],
                        path_arg,
                        label=entry["label"],
                        configure=_configure,
                        need_chroms=(need_chroms and idx == 0),
                    )
                prepared.append((entry, ds_obj, chroms))

            created_pairs: list[tuple[Any, ReadPoolRecord]] = []
            inserted_objs: list[tuple[str, Any]] = []
            rollback_datasets: list[Any] = []
            try:
                with lock:
                    try:
                        # Revalidate every source object & generation inside the same commit lock (H5).
                        for src_id, (expected_src, expected_gen) in captured_sources.items():
                            live_src = state.datasets.get(src_id)
                            if live_src is not expected_src:
                                raise ReadPoolError(f"Source dataset {src_id!r} was closed or replaced during pop-out.", status_code=409)
                            if dataset_generation(state, src_id) != expected_gen:
                                raise ReadPoolError(
                                    f"Source dataset {src_id!r} changed while preparing the pop-out; retry.",
                                    status_code=409,
                                )

                        for entry, ds_obj, chroms in prepared:
                            did = entry["dataset_id"]
                            entry_mat = entry["materialized"]
                            if not ds_obj.color:
                                ds_obj.color = DATASET_COLORS[len(state.datasets) % len(DATASET_COLORS)]
                            state.datasets[did] = ds_obj
                            state.dataset_order.append(did)
                            inserted_objs.append((did, ds_obj))
                            if not state.chroms and chroms is not None:
                                state.chroms = chroms
                                state.chrom_map = build_chrom_map(state.chroms)
                            if hasattr(state, "infer_circular_chroms_from_dataset") and not entry_mat.get("lazy"):
                                state.infer_circular_chroms_from_dataset(ds_obj)

                            record = ReadPoolRecord(
                                dataset_id=did,
                                metadata=copy.deepcopy(ds_obj.read_pool),
                                members=entry["members"],
                                starting_members=entry["starting_members"],
                                fit_members=entry["fit_members"],
                                windows=entry["windows"],
                                source_paths=entry["source_paths"],
                                source_fingerprints=entry["source_fingerprints"],
                                materialized_dir=entry_mat["dir"],
                                materialized_paths=list(entry_mat["paths"]),
                                artifact_key=entry_mat["artifact_key"],
                                source_policy=entry["policy_dict"],
                                admissions=entry["admissions"],
                                library_indices=list(entry_mat["library_indices"]),
                                source_molecule_groups=entry["source_molecule_groups"],
                                exact_qname_only=bool(entry_mat.get("exact_qname_only", False)),
                                source_generation=entry["source_generation"],
                            )
                            replaced_ref = register_pool_record(
                                state,
                                record,
                                transfer_artifact_ref=not entry_mat.get("lazy"),
                                defer_release=True,
                            )
                            if entry_mat.get("lazy"):
                                ds_obj._pool_materializer = lambda _state=state, _did=did: ensure_pool_materialized(_state, _did)
                            else:
                                # Ownership of this entry's temporary artifact ref has transferred to the pool registry.
                                artifact_pair = (entry_mat["artifact_key"], entry_mat["dir"])
                                if artifact_pair in built_artifacts:
                                    built_artifacts.remove(artifact_pair)
                            if replaced_ref is not None:
                                built_artifacts.append(replaced_ref)
                            _assign_panel_genome_if_present(state, did, entry["panel_genome_key"])
                            created_pairs.append((ds_obj, record))

                        req_dict = req.model_dump() if hasattr(req, "model_dump") else (req if isinstance(req, dict) else {})
                        record_popout_batch_locked(state, created_pairs, req_payload=req_dict)
                    except Exception:
                        # Roll back ONLY exact Dataset objects owned by this batch (never concurrently replaced IDs).
                        # Detach pools inside state_lock; release native handles strictly OUTSIDE lock (R11-M01, R14-M06)!
                        from services.read_pools import detach_pool
                        for did, ds_obj in reversed(inserted_objs):
                            if state.datasets.get(did) is ds_obj:
                                state.datasets.pop(did, None)
                                if did in state.dataset_order:
                                    state.dataset_order.remove(did)
                                detached = detach_pool(state, did)
                                if detached is not None and detached.artifact_key and detached.materialized_dir:
                                    built_artifacts.append((detached.artifact_key, detached.materialized_dir))
                            rollback_datasets.append(ds_obj)
                        for _, ds_obj, _ in prepared:
                            if (ds_obj.id, ds_obj) not in inserted_objs:
                                rollback_datasets.append(ds_obj)
                        raise
            except Exception:
                for ds_obj in rollback_datasets:
                    release_dataset_handles(ds_obj)
                raise
        finally:
            with lock:
                for did in reserved_ids:
                    _reserved(state).discard(did)

        return {
            "success": True,
            "datasets": [ds.to_dict() for ds, _ in created_pairs],
            "pools": [_format_pool_summary(ds, rec) for ds, rec in created_pairs],
        }
    except Exception:
        for akey, adir in built_artifacts:
            release_artifact_ref(akey, adir)
        raise


def get_read_pool_payload(state: Any, dataset_id: str, *, include_members: bool = False) -> dict[str, Any]:
    resolved = state.resolve_dataset_id(dataset_id)
    if not resolved or resolved not in state.datasets:
        raise ReadPoolError(f"Dataset not found: {dataset_id!r}", status_code=404)
    ds = state.datasets[resolved]
    rec = get_pool_record(state, resolved)
    if not getattr(ds, "read_pool", None) or rec is None:
        raise ReadPoolError(f"Dataset {resolved!r} is not a cluster pop-out dataset.", status_code=400)
    payload: dict[str, Any] = {
        "success": True,
        "dataset_id": resolved,
        "read_pool": copy.deepcopy(ds.read_pool),
    }
    if include_members:
        payload["members"] = sorted(rec.members)
        payload["starting_members"] = sorted(rec.starting_members)
        payload["fit_members"] = sorted(rec.fit_members)
        payload["windows"] = [dict(w) for w in rec.windows]
        payload["admissions"] = strip_admission_runtime(rec.admissions)
        payload["source_policy"] = dict(rec.source_policy)
        payload["source_fingerprints"] = [
            {"path": p, **dict(fp)} for p, fp in sorted(rec.source_fingerprints.items())
        ]
    return payload


def _windows_overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return a["chrom"] == b["chrom"] and int(a["start"]) < int(b["end"]) and int(a["end"]) > int(b["start"])


def _run_server_follow_refill(
    state: Any,
    source: Any,
    pool_meta: dict[str, Any],
    view: dict[str, Any],
    *,
    read_ids: Optional[list[str]] = None,
    exclude_read_ids: Optional[list[str]] = None,
    strand: Optional[str] = None,
) -> list[str]:
    """Run an unpublished refill assignment pass on the server for headless / explicit follow refresh."""
    from models.requests import AssignToClustersRequest, ClusterViewport, PeakRegion
    from services.clustering_endpoint import fit_assignments as server_fit_assignments
    from services.clustering_endpoint import run_assign_to_clusters_endpoint
    from services.read_policy import ReadPolicy

    fit_model = pool_meta.get("fit_model") or {}
    patterns = fit_model.get("patterns") or {}
    centroids = fit_model.get("centroids") or {}
    peaks_raw = fit_model.get("peak_regions") or getattr(source, "cluster_peak_regions", None) or []
    if not peaks_raw or (not patterns and not centroids):
        return []
    peaks = [
        PeakRegion(
            start=int(p["start"]),
            end=int(p["end"]),
            mode=str(p.get("mode") or "accessibility"),
        )
        for p in peaks_raw
        if isinstance(p, dict) and p.get("start") is not None and p.get("end") is not None
    ]
    if not peaks:
        return []
    policy = ReadPolicy.capture(state)
    feature_settings = fit_model.get("feature_settings") or {}
    effective_strand = strand if strand is not None else pool_meta.get("strand")
    # Pass `cluster_metric_cohort` matching AssignToClustersRequest (M5) and `strand` (M6).
    metric_cohort = fit_model.get("metric_cohort") or feature_settings.get("metric_cohort")
    req = AssignToClustersRequest(
        chrom=view["chrom"],
        start=int(view["start"]),
        end=int(view["end"]),
        peak_regions=peaks,
        cluster_patterns=patterns if patterns else {},
        cluster_centroids=centroids if centroids else None,
        cluster_peak_widths=fit_model.get("peak_widths"),
        dataset_ids=[source.id],
        viewports=[
            ClusterViewport(
                dataset_id=source.id,
                result_key=source.id,
                chrom=view["chrom"],
                start=int(view["start"]),
                end=int(view["end"]),
                read_ids=read_ids,
                exclude_read_ids=exclude_read_ids,
                strand=effective_strand,
            )
        ],
        spanning=policy.spanning,
        overlap_mode=str(fit_model.get("overlap_mode") or "aggressive"),
        max_distance=float(fit_model.get("max_distance") if fit_model.get("max_distance") is not None else 0.5),
        subnucleosomal_threshold=int(
            fit_model.get("subnucleosomal_threshold")
            or feature_settings.get("subnucleosomal_threshold")
            or 80
        ),
        accessibility_threshold=float(
            fit_model.get("accessibility_threshold")
            if fit_model.get("accessibility_threshold") is not None
            else 0.5
        ),
        cluster_feature_rules=fit_model.get("feature_rules") or feature_settings.get("cluster_feature_rules") or [],
        cluster_metric_cohort=metric_cohort,
        label_space=pool_meta.get("label_space"),
        publish=False,
    )
    res = run_assign_to_clusters_endpoint(
        state=state,
        req=req,
        chrom=view["chrom"],
        start=int(view["start"]),
        end=int(view["end"]),
        spanning=policy.spanning,
        publish=False,
    )
    assigned = ((res.get("results") or {}).get(source.id) or {}).get("assignments") or {}
    wanted_cids = {int(c) for c in (pool_meta.get("cluster_ids") or [])}
    fit_map = server_fit_assignments(source) or {}
    matched = []
    for rid, cid in assigned.items():
        final_cid = int(fit_map[rid]) if rid in fit_map else int(cid)
        if final_cid in wanted_cids:
            matched.append(str(rid))
    return canonical_members(matched)


def _pause_pool_locked(state: Any, resolved: str, ds: Any, rec: ReadPoolRecord, reason: str) -> dict[str, Any]:
    ds.read_pool["follow_status"] = "paused"
    ds.read_pool["follow_pause_reason"] = reason
    paused_rec = rec.copy()
    paused_rec.metadata = copy.deepcopy(ds.read_pool)
    # Same artifact_key as prior record, defer_release=True guarantees zero filesystem I/O under state_lock (R12-M05).
    register_pool_record(state, paused_rec, defer_release=True)
    return {
        "success": True,
        "changed": False,
        "paused": True,
        "dataset": ds.to_dict(),
        "read_pool": copy.deepcopy(ds.read_pool),
        "added": 0,
    }


def _check_source_follow_valid(
    state: Any,
    ds: Any,
    payload: dict[str, Any],
) -> tuple[Optional[Any], Optional[str]]:
    src_id = ds.read_pool.get("source_dataset_id")
    source = state.datasets.get(src_id) if src_id else None
    if source is None:
        return None, "Source dataset is closed; keeping frozen molecules."
    if source.to_dict()["source_identity"] != ds.read_pool.get("source_identity"):
        return None, "Source dataset changed; keeping frozen molecules."
    if not payload.get("reconnect"):
        expected_rev = ds.read_pool.get("fit_revision")
        current_rev = _current_fit_revision(source)
        if expected_rev and current_rev and current_rev != expected_rev:
            return None, "Source clustering was replaced; keeping frozen molecules."
        expected_fit_id = ds.read_pool.get("fit_id")
        current_fit_id = payload.get("source_fit_id") or getattr(source, "cluster_fit_id", None)
        if expected_fit_id and current_fit_id and current_fit_id != expected_fit_id:
            return None, "Source clustering was replaced; keeping frozen molecules."
    return source, None


def refresh_read_pool_for_request(
    state: Any,
    dataset_id: str,
    req: Any,
    *,
    jupyter_state: Any = None,
) -> dict[str, Any]:
    """Refresh a Follow-mode pop-out when panning/zooming out within the fitted region.

    Keeps all previously admitted molecules under their original admission windows & policies,
    merges in eligible newly assigned reads in `view` respecting notebook/panel/exclusion/parent scopes,
    and revalidates mode, generation, source identity, and fit revision atomically under `state_lock`.
    """
    from services.dataset_registration import invalidate_dataset_caches
    from services.file_handles import handles
    from services.genome_loading import state_lock
    from services.plasmid_reconcile import contig_links as get_contig_links
    from services.read_policy import ReadPolicy

    payload = req.model_dump() if hasattr(req, "model_dump") else dict(req or {})
    nb_filters = getattr(jupyter_state, "read_filter", None) if jupyter_state is not None else None
    nb_filter_map = nb_filters if isinstance(nb_filters, dict) else {}

    # Retry cleanly if a concurrent refresh commits first, merging both additions (H4).
    for _attempt in range(3):
        lock = state_lock(state)
        with lock:
            resolved = state.resolve_dataset_id(dataset_id)
            if not resolved or resolved not in state.datasets:
                raise ReadPoolError(f"Dataset not found: {dataset_id!r}", status_code=404)
            ds = state.datasets[resolved]
            rec = get_pool_record(state, resolved)
            if not getattr(ds, "read_pool", None) or rec is None:
                raise ReadPoolError(f"Dataset {resolved!r} is not a cluster pop-out dataset.", status_code=400)
            if ds.read_pool.get("mode") != "follow":
                raise ReadPoolError(
                    f"{ds.label} is frozen; only Follow-mode pop-outs can refresh membership.",
                    status_code=409,
                )
            source, pause_reason = _check_source_follow_valid(state, ds, payload)
            if pause_reason is not None:
                return _pause_pool_locked(state, resolved, ds, rec, pause_reason)
            initial_gen = int(ds.read_pool.get("generation") or 1)
            initial_rec = rec
            pool_meta_snap = copy.deepcopy(ds.read_pool)
            src_id = pool_meta_snap.get("source_dataset_id")
            parent_rec = get_pool_record(state, src_id) if src_id else None
            allowed_parent_members = parent_rec.members if parent_rec is not None else None

        view = (
            normalize_window({"chrom": payload["chrom"], "start": payload["start"], "end": payload["end"]})
            if payload.get("chrom") and payload.get("end") is not None
            else dict(pool_meta_snap["origin"])
        )
        fitted_region = pool_meta_snap.get("fitted_region") or pool_meta_snap["origin"]
        if not _windows_overlap(view, fitted_region):
            return {
                "success": True,
                "changed": False,
                "outside_fitted_region": True,
                "dataset": ds.to_dict(),
                "read_pool": copy.deepcopy(ds.read_pool),
                "added": 0,
            }

        # Enforce notebook read filter + request read_ids + exclude_read_ids + parent pool boundary (H2).
        nb_filter = nb_filter_map.get(src_id) if src_id else None
        effective_read_ids = _intersect_read_ids(payload.get("read_ids"), nb_filter)
        effective_exclude_ids = payload.get("exclude_read_ids")
        effective_strand = payload.get("strand") if payload.get("strand") is not None else pool_meta_snap.get("strand")

        if payload.get("added_members") is not None:
            raw_candidates = canonical_members(payload["added_members"])
        else:
            raw_candidates = _run_server_follow_refill(
                state,
                source,
                pool_meta_snap,
                view,
                read_ids=effective_read_ids,
                exclude_read_ids=effective_exclude_ids,
                strand=effective_strand,
            )

        scoped_candidates = _scope_filter_ids(
            raw_candidates,
            read_ids=effective_read_ids,
            exclude_read_ids=effective_exclude_ids,
            allowed_parent_members=allowed_parent_members,
        )
        new_candidates = [r for r in scoped_candidates if r not in initial_rec.members]
        combined_members = canonical_members(set(initial_rec.starting_members) | set(initial_rec.members) | set(new_candidates))
        if len(combined_members) > MAX_POPOUT_MEMBERS:
            raise ReadPoolError(
                f"Refreshed pop-out would exceed {MAX_POPOUT_MEMBERS:,} reads.",
                status_code=400,
            )
        next_windows = merge_windows([*initial_rec.windows, view])

        # Short-circuit if windows are already covered and no new eligible reads were found.
        if next_windows == initial_rec.windows and not new_candidates:
            deferred_release: Optional[tuple[str, str]] = None
            with lock:
                if state.datasets.get(resolved) is ds and get_pool_record(state, resolved) is initial_rec:
                    if ds.read_pool.get("follow_status") == "paused" and payload.get("reconnect"):
                        ds.read_pool["follow_status"] = "active"
                        ds.read_pool["follow_pause_reason"] = None
                        updated_rec = initial_rec.copy()
                        updated_rec.metadata = copy.deepcopy(ds.read_pool)
                        deferred_release = register_pool_record(state, updated_rec, defer_release=True)
            if deferred_release is not None:
                release_artifact_ref(*deferred_release)
            return {
                "success": True,
                "changed": False,
                "dataset": ds.to_dict(),
                "read_pool": copy.deepcopy(ds.read_pool),
                "added": 0,
            }

        policy = ReadPolicy.capture(state)
        links = get_contig_links(state)
        # Preserve every prior admission slice verbatim (H3) and append a slice ONLY for newly added reads!
        prior_admissions = strip_admission_runtime(initial_rec.admissions) if initial_rec.admissions else [{
            "members": sorted(initial_rec.members),
            "windows": [dict(w) for w in initial_rec.windows],
            "policy": dict(initial_rec.source_policy or policy.as_dict()),
        }]
        next_admissions = list(prior_admissions)
        if new_candidates:
            next_admissions.append({
                "members": list(new_candidates),
                "windows": [dict(view)],
                "policy": policy.as_dict(),
            })

        mat = materialize_read_pool_bams(
            state,
            initial_rec.source_paths,
            next_windows,
            combined_members,
            policy=policy,
            contig_links=links,
            source_molecule_groups=initial_rec.source_molecule_groups,
            admissions=next_admissions,
            retain_ref=True,
        )
        retained_ref: Optional[tuple[str, str]] = (mat["artifact_key"], mat["dir"])
        replaced_ref: Optional[tuple[str, str]] = None
        detached_handles: list = []
        try:
            matched_set = frozenset(mat["matched_members"])
            added_count = len(matched_set - initial_rec.members)
            new_digest = mat["membership_digest"]
            membership_changed = new_digest != pool_meta_snap.get("membership_digest")
            paths_changed = mat["paths"] != initial_rec.materialized_paths
            changed = membership_changed or (bool(initial_rec.materialized_paths) and paths_changed)

            # Keep exact matched members in the appended admission slice so restore replays identically.
            if new_candidates:
                actually_added = sorted(m for m in new_candidates if m in matched_set)
                if actually_added:
                    next_admissions[-1]["members"] = actually_added
                else:
                    next_admissions.pop()

            with lock:
                if resolved not in state.datasets or state.datasets[resolved] is not ds:
                    raise ReadPoolError(f"Dataset {resolved!r} changed during refresh.", status_code=409)
                if ds.read_pool.get("mode") != "follow":
                    raise ReadPoolError(
                        f"{ds.label} was frozen during refresh; keeping frozen molecules.",
                        status_code=409,
                    )
                _, pause_reason_now = _check_source_follow_valid(state, ds, payload)
                if pause_reason_now is not None:
                    return _pause_pool_locked(state, resolved, ds, get_pool_record(state, resolved) or initial_rec, pause_reason_now)

                if get_pool_record(state, resolved) is not initial_rec or int(ds.read_pool.get("generation") or 1) != initial_gen:
                    # Another refresh committed concurrently; discard stale work and retry merging both additions (H4).
                    continue

                old_paths = list(ds.peek_paths() if hasattr(ds, "peek_paths") else ds.paths)
                if paths_changed or changed:
                    ds.paths = list(mat["paths"])
                    ds.path = mat["paths"][0]
                    ds.molecule_groups = [list(g) for g in (mat.get("molecule_groups") or [])]
                    ds.read_pool["library_indices"] = list(mat["library_indices"])
                if changed:
                    ds.read_pool["generation"] = initial_gen + 1
                    ds.read_pool["membership_digest"] = new_digest
                    ds.read_pool["count"] = len(matched_set)
                    ds.read_pool["fit_count"] = len(initial_rec.fit_members & matched_set)
                    ds.read_pool["refill_count"] = len(matched_set - initial_rec.fit_members)
                ds.read_pool["windows"] = [dict(w) for w in mat["windows"]]
                ds.read_pool["follow_status"] = "active"
                ds.read_pool["follow_pause_reason"] = None
                if payload.get("reconnect"):
                    ds.read_pool["fit_revision"] = _current_fit_revision(source)
                    ds.read_pool["fit_id"] = getattr(source, "cluster_fit_id", ds.read_pool.get("fit_id"))
                new_rec = ReadPoolRecord(
                    dataset_id=resolved,
                    metadata=copy.deepcopy(ds.read_pool),
                    members=matched_set,
                    starting_members=initial_rec.starting_members,
                    fit_members=initial_rec.fit_members,
                    windows=[dict(w) for w in mat["windows"]],
                    source_paths=initial_rec.source_paths,
                    source_fingerprints=initial_rec.source_fingerprints,
                    materialized_dir=mat["dir"],
                    materialized_paths=list(mat["paths"]),
                    artifact_key=mat["artifact_key"],
                    source_policy=dict(initial_rec.source_policy or policy.as_dict()),
                    admissions=next_admissions,
                    library_indices=list(mat["library_indices"]),
                    source_molecule_groups=list(initial_rec.source_molecule_groups),
                )
                replaced_ref = register_pool_record(state, new_rec, transfer_artifact_ref=True, defer_release=True)
                retained_ref = None
                if changed:
                    invalidate_dataset_caches(state, resolved)
                    for p in old_paths:
                        if p not in ds.paths:
                            detached_handles.extend(handles.discard(p, defer_close=True))

            from services.popout_tree import sync_popout_node
            sync_popout_node(state, resolved)

            if detached_handles:
                from services.file_handles import close_detached_handles
                close_detached_handles(detached_handles)
                detached_handles.clear()
            if replaced_ref is not None:
                release_artifact_ref(*replaced_ref)
                replaced_ref = None
            return {
                "success": True,
                "changed": changed,
                "dataset": ds.to_dict(),
                "read_pool": copy.deepcopy(ds.read_pool),
                "added": added_count,
            }
        finally:
            if detached_handles:
                from services.file_handles import close_detached_handles
                close_detached_handles(detached_handles)
            if retained_ref is not None:
                release_artifact_ref(*retained_ref)
            if replaced_ref is not None:
                release_artifact_ref(*replaced_ref)

    raise ReadPoolError("Cluster pop-out was modified concurrently; retry refresh.", status_code=409)


def freeze_read_pool_for_request(state: Any, dataset_id: str) -> dict[str, Any]:
    """Convert a Follow-mode pop-out into a frozen snapshot keeping its exact current molecules."""
    from services.genome_loading import state_lock
    from services.workspace_generation import bump_workspace_mutation_rev

    with state_lock(state):
        resolved = state.resolve_dataset_id(dataset_id)
        if not resolved or resolved not in state.datasets:
            raise ReadPoolError(f"Dataset not found: {dataset_id!r}", status_code=404)
        ds = state.datasets[resolved]
        rec = get_pool_record(state, resolved)
        if not getattr(ds, "read_pool", None) or rec is None:
            raise ReadPoolError(f"Dataset {resolved!r} is not a cluster pop-out dataset.", status_code=400)
        ds.read_pool["mode"] = "freeze"
        ds.read_pool["follow_status"] = "frozen"
        ds.read_pool["follow_pause_reason"] = None
        # Replace pool record object so any concurrent in-flight refresh immediately detects state change (H4).
        frozen_rec = rec.copy()
        frozen_rec.metadata = copy.deepcopy(ds.read_pool)
        deferred_freeze_rel = register_pool_record(state, frozen_rec, defer_release=True)
        bump_workspace_mutation_rev(state)
        rp_copy = copy.deepcopy(ds.read_pool)
    from services.popout_tree import sync_popout_node
    sync_popout_node(state, resolved, skip_cache_stat=True)
    if deferred_freeze_rel is not None:
        release_artifact_ref(*deferred_freeze_rel)
    # Build ds.to_dict() strictly OUTSIDE state_lock(state) so realpath/lstat/makedirs never run under lock (R10-M01).
    return {"success": True, "dataset": ds.to_dict(), "read_pool": rp_copy}


def restore_read_pool_dataset(
    state: Any,
    dataset_data: dict[str, Any],
    *,
    read_pools_section: Optional[dict[str, Any]] = None,
    verify_fingerprints: bool = True,
    pending_entries: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Rebuild and register a pop-out dataset from saved session or undo state.

    Validates follow acyclicity, requires a complete one-to-one source fingerprint match when
    `verify_fingerprints=True`, and rejects any materialized membership difference rather than
    silently widening or shrinking the saved cohort.
    """
    from services.dataset_registration import register_read_pool_dataset
    from services.plasmid_reconcile import contig_links as get_contig_links
    from services.read_policy import ReadPolicy, policy_from_dict
    from services.session_files import (
        file_fingerprint,
        resolve_read_pool_payload,
        resolve_read_pool_source_paths,
    )

    meta = dataset_data.get("read_pool")
    if not isinstance(meta, dict):
        raise ReadPoolError("Missing read_pool descriptor.")

    # Use canonical pool-payload resolution shared with dependency inventory (R9-H10).
    digest = str(meta.get("membership_digest") or "")
    pool_payload = resolve_read_pool_payload(dataset_data, read_pools_section)
    if not isinstance(pool_payload, dict) or not pool_payload.get("members"):
        raise ReadPoolError(
            f"Saved session is missing membership payload for cluster pop-out {dataset_data.get('label') or dataset_data.get('id')!r}."
        )

    members = canonical_members(pool_payload["members"])
    if digest and membership_digest(members) != digest:
        raise ReadPoolError(
            f"Membership digest mismatch for cluster pop-out {dataset_data.get('label') or dataset_data.get('id')!r}."
        )

    mode = normalize_mode(meta.get("mode"))
    src_id = meta.get("source_dataset_id")
    wanted_id_hint = dataset_data.get("id")
    _validate_follow_acyclic(
        state,
        str(wanted_id_hint) if wanted_id_hint else None,
        str(src_id) if src_id else None,
        mode,
        pending_entries=pending_entries,
    )

    source_paths = resolve_read_pool_source_paths(dataset_data, read_pools_section)
    if not source_paths:
        src_ds = state.datasets.get(src_id) if src_id else None
        if src_ds is not None:
            source_paths = list(src_ds.paths)
    if not source_paths:
        raise ReadPoolError(
            f"Cluster pop-out {dataset_data.get('label') or dataset_data.get('id')!r} has no source BAM paths."
        )

    raw_fps = pool_payload.get("source_fingerprints") or []
    saved_fps: dict[str, dict[str, Any]] = {}
    if isinstance(raw_fps, dict):
        saved_fps = {str(k): dict(v) for k, v in raw_fps.items() if isinstance(v, dict)}
    elif isinstance(raw_fps, list):
        for item in raw_fps:
            if isinstance(item, dict) and item.get("path"):
                saved_fps[str(item["path"])] = {k: v for k, v in item.items() if k != "path"}

    local_paths = [p for p in source_paths if "://" not in p]
    for p in local_paths:
        if not os.path.isfile(p):
            raise ReadPoolError(
                f"Source BAM missing for cluster pop-out {dataset_data.get('label') or dataset_data.get('id')!r}: {p}"
            )

    # Require a complete one-to-one fingerprint match for every local source path when verifying (H9).
    if verify_fingerprints and local_paths:
        if not saved_fps:
            raise ReadPoolError(
                f"Saved session is missing source file fingerprints for cluster pop-out {dataset_data.get('label') or dataset_data.get('id')!r}."
            )
        norm_local = {os.path.abspath(p): p for p in local_paths}
        norm_saved = {os.path.abspath(k): v for k, v in saved_fps.items()}
        if set(norm_local.keys()) != set(norm_saved.keys()):
            raise ReadPoolError(
                f"Source BAM list changed since cluster pop-out {dataset_data.get('label') or dataset_data.get('id')!r} was created; "
                "relink the original source file(s) instead of substituting another file."
            )
        for abs_p, raw_p in norm_local.items():
            current_fp = file_fingerprint(raw_p)
            if current_fp != norm_saved[abs_p]:
                raise ReadPoolError(
                    f"Source BAM changed since cluster pop-out was created ({os.path.basename(raw_p)}); "
                    "relink the original source file instead of widening the pop-out."
                )

    windows = pool_payload.get("windows") or meta.get("windows") or [meta["origin"]]
    saved_policy = pool_payload.get("source_policy")
    policy = policy_from_dict(saved_policy) if isinstance(saved_policy, dict) and saved_policy else ReadPolicy.capture(state)
    saved_admissions = pool_payload.get("admissions")
    portable_mol_groups = [
        [str(p), str(g)]
        for p, g in (pool_payload.get("source_molecule_groups") or dataset_data.get("molecule_groups") or [])
        if p and g
    ]
    links = get_contig_links(state)

    mat = materialize_read_pool_bams(
        state,
        source_paths,
        windows,
        members,
        policy=policy,
        contig_links=links,
        source_molecule_groups=portable_mol_groups,
        admissions=saved_admissions if isinstance(saved_admissions, list) and saved_admissions else None,
        retain_ref=True,
    )
    retained_ref: Optional[tuple[str, str]] = (mat["artifact_key"], mat["dir"])
    try:
        matched_set = frozenset(mat["matched_members"])
        # Reject any difference between saved and materialized membership instead of silently changing it (H9).
        if matched_set != frozenset(members) or (digest and mat["membership_digest"] != digest):
            raise ReadPoolError(
                f"Materialized membership does not match saved digest for cluster pop-out "
                f"{dataset_data.get('label') or dataset_data.get('id')!r} "
                f"(expected {len(members)} reads, found {len(matched_set)}).",
                status_code=409,
            )

        starting_set = frozenset(canonical_members(pool_payload.get("starting_members") or members)) & matched_set
        fit_set = frozenset(canonical_members(pool_payload.get("fit_members") or [])) & matched_set

        restored_meta = copy.deepcopy(meta)
        restored_meta["mode"] = mode
        restored_meta["source_paths"] = list(source_paths)
        restored_meta["library_indices"] = list(mat["library_indices"])
        restored_meta["windows"] = [dict(w) for w in mat["windows"]]
        restored_meta["count"] = len(matched_set)
        restored_meta["fit_count"] = len(fit_set)
        restored_meta["refill_count"] = len(matched_set - fit_set)
        restored_meta["membership_digest"] = mat["membership_digest"]
        src_ds = state.datasets.get(src_id) if src_id else None
        if mode == "follow":
            if src_ds is None:
                restored_meta["follow_status"] = "paused"
                restored_meta["follow_pause_reason"] = "Source dataset is not open; keeping frozen molecules."
            elif src_ds.to_dict()["source_identity"] != restored_meta.get("source_identity"):
                restored_meta["follow_status"] = "paused"
                restored_meta["follow_pause_reason"] = "Source dataset changed; keeping frozen molecules."

        mat_paths = mat["paths"]
        path_arg = mat_paths if len(mat_paths) > 1 else mat_paths[0]
        wanted_id = str(wanted_id_hint or _pool_dataset_id(src_id or "src", restored_meta.get("cluster_ids") or [0], mat["membership_digest"]))
        label = dataset_data.get("label") or wanted_id
        color = dataset_data.get("color") or default_cluster_color((restored_meta.get("cluster_ids") or [0])[0])

        def _configure(ds):
            ds.read_pool = copy.deepcopy(restored_meta)
            _inherit_source_metadata(
                src_ds,
                ds,
                remapped_groups=mat.get("molecule_groups"),
                portable_groups=portable_mol_groups,
            )
            if dataset_data.get("joint_dedup"):
                ds.joint_dedup = dataset_data["joint_dedup"]

        ds = register_read_pool_dataset(state, wanted_id, path_arg, label=label, configure=_configure)
        ds.color = color
        restored_admissions = (
            strip_admission_runtime(saved_admissions)
            if isinstance(saved_admissions, list) and saved_admissions
            else [{"members": sorted(matched_set), "windows": [dict(w) for w in mat["windows"]], "policy": policy.as_dict()}]
        )
        rec = ReadPoolRecord(
            dataset_id=ds.id,
            metadata=copy.deepcopy(ds.read_pool),
            members=matched_set,
            starting_members=starting_set or matched_set,
            fit_members=fit_set,
            windows=[dict(w) for w in mat["windows"]],
            source_paths=list(source_paths),
            source_fingerprints=compute_source_fingerprints(source_paths),
            materialized_dir=mat["dir"],
            materialized_paths=list(mat_paths),
            artifact_key=mat["artifact_key"],
            source_policy=policy.as_dict(),
            admissions=restored_admissions,
            library_indices=list(mat["library_indices"]),
            source_molecule_groups=portable_mol_groups,
        )
        register_pool_record(state, rec, transfer_artifact_ref=True)
        retained_ref = None
        gkey = restored_meta.get("panel_genome_key") or (_panel_genome_key_for(state, src_id) if src_id and src_ds is not None else None)
        _assign_panel_genome_if_present(state, ds.id, gkey)
        from services.popout_tree import sync_popout_node
        sync_popout_node(state, ds.id)
        return {"success": True, "dataset": ds.to_dict(), "dataset_obj": ds}
    finally:
        if retained_ref is not None:
            release_artifact_ref(*retained_ref)
