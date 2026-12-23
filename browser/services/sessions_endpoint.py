"""Session export/import payload helpers."""
from __future__ import annotations

import copy
import math
import os
from datetime import datetime, timezone

from plugins.packs import (
    PACK_PARTS_KEY,
    dataset_session_fields,
    finalize_pack_session_exports,
    loaded_packs,
    prepare_pack_session_exports,
    restorer_for,
    run_hooks,
)
from utils.validation import is_url
from services.popout_tree import export_tree_for_session as _export_tree_for_session
from services import remote_access as _remote_access_mod  # noqa: F401 - warm before locked export
from services import runtime as _runtime_mod  # noqa: F401 - warm before locked export


def load_gtf(path):
    from services.gene_annotations import load_gtf as _load_gtf

    return _load_gtf(path)


def _portable_path(path, *, cwd: str | None = None):
    """Absolute local paths, so a session does not depend on the directory the
    server was started from; URLs and virtual paths (motif://) unchanged.

    When ``cwd`` is supplied (captured outside workspace locks), resolves relative
    paths purely in memory with ZERO ``os.getcwd()`` calls (R20-M01).
    """
    if not path or not isinstance(path, str) or is_url(path) or "://" in path or os.path.isabs(path):
        return path
    if cwd is not None:
        return os.path.normpath(os.path.join(cwd, path))
    return os.path.abspath(path)


def _fiberbrowser_version() -> str:
    from version import __version__
    return __version__


def _fiberhmm_version():
    try:
        from services.fiberhmm_runtime import fiberhmm_version
        return fiberhmm_version()
    except Exception:
        return None


def _normalize_int_keyed_dict(raw):
    """Restore integer keys turned into strings by JSON serialization (e.g. cluster_patterns, element_read_ids)."""
    if not isinstance(raw, dict):
        return raw
    out = {}
    for k, v in raw.items():
        if isinstance(k, int):
            out[k] = v
        elif isinstance(k, str):
            try:
                out[int(k)] = v
            except ValueError:
                out[k] = v
        else:
            out[k] = v
    return out


def _serialize_cluster_element_info(element_info) -> dict | None:
    if not isinstance(element_info, dict):
        return None
    import copy
    out = {
        "n_elements": element_info.get("n_elements"),
        "cluster_patterns": copy.deepcopy(element_info.get("cluster_patterns")),
        "element_read_ids": copy.deepcopy(element_info.get("element_read_ids")),
        "method": element_info.get("method"),
    }
    if element_info.get("elements"):
        out["elements"] = copy.deepcopy(element_info["elements"])
    return out


def _restore_cluster_element_info(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    import copy
    out = {
        "n_elements": raw.get("n_elements"),
        "cluster_patterns": _normalize_int_keyed_dict(copy.deepcopy(raw.get("cluster_patterns"))),
        "element_read_ids": _normalize_int_keyed_dict(copy.deepcopy(raw.get("element_read_ids"))),
        "method": raw.get("method"),
    }
    if raw.get("elements"):
        out["elements"] = copy.deepcopy(raw["elements"])
    return out


def _restore_cluster_model(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    import copy
    model = copy.deepcopy(raw)
    if isinstance(model.get("patterns"), dict):
        model["patterns"] = _normalize_int_keyed_dict(model["patterns"])
    if isinstance(model.get("centroids"), dict):
        model["centroids"] = _normalize_int_keyed_dict(model["centroids"])
    return model


def build_live_figure_state(
    viewport: dict | None,
    frontend_state: dict | None,
    generation: int,
    *,
    panel_read_scopes: dict | None = None,
    layout: dict | None = None,
) -> dict:
    """Build a complete, generation-scoped ``live_figure_state`` dict compatible with ``live_state_summary`` (M04)."""
    import time
    return {
        "viewport": copy.deepcopy(viewport) if isinstance(viewport, dict) else {},
        "frontend_state": copy.deepcopy(frontend_state) if isinstance(frontend_state, dict) else {},
        "layout": copy.deepcopy(layout) if isinstance(layout, dict) else None,
        "workspace_generation": int(generation),
        "panel_read_scopes": copy.deepcopy(panel_read_scopes) if isinstance(panel_read_scopes, dict) else {},
        "updated_at": time.time(),
    }


def apply_replacement_viewport(state, viewport: dict | None) -> None:
    """Set or explicitly clear ``_current_chrom/_start/_end`` on workspace replacement (M04)."""
    vp = viewport if isinstance(viewport, dict) else {}
    chrom = vp.get("chrom")
    start = vp.get("start")
    end = vp.get("end")
    if (
        isinstance(chrom, str)
        and chrom
        and isinstance(start, int) and not isinstance(start, bool)
        and isinstance(end, int) and not isinstance(end, bool)
    ):
        state._current_chrom = chrom
        state._current_start = start
        state._current_end = end
    else:
        state._current_chrom = None
        state._current_start = None
        state._current_end = None


_UNSET_CONSENSUS = object()


def build_session_core(
    state,
    *,
    chrom=None,
    start=None,
    end=None,
    frontend_state=None,
    now: datetime | None = None,
    dafc_state=None,
    include_read_settings: bool = True,
    include_refill: bool = True,
    export_hub_scans: bool = True,
    compute_file_fingerprints: bool = True,
    pre_exported_consensus=_UNSET_CONSENSUS,
    defer_pack_exports: bool = False,
    cwd: str | None = None,
    strict_panel_metadata: bool = False,
) -> dict:
    """Shared session-core serializer used by BOTH session export and checkpoints.

    Captures datasets, overlays, orthogonal tracks, GTF, main/panel references,
    pop-out read pools (v2.1), complete backend cluster metadata (including
    ``cluster_element_info``, ``cluster_model`` and ``refill`` kept separately from
    fit-only ``assignments``), authoritative workspace ``read_settings``, frozen
    consensus runs, embedded Hub scans, plugin pack parts, annotations, contact map
    source, and local file fingerprints.
    """
    import copy

    def _pp(p):
        return _portable_path(p, cwd=cwd)

    timestamp = now or datetime.now(timezone.utc)
    # R20-H08: Compute explicit main-reference circular and linear topology overrides so
    # user circular toggles (including disabling circular mode on a plasmid) persist exactly!
    live_circ = getattr(state, "circular_chroms", None) or {}
    user_circular_overrides = sorted(
        str(name)
        for name, meta in live_circ.items()
        if isinstance(meta, dict) and meta.get("source") == "user"
    )
    explicit_linear_set = {str(x) for x in (getattr(state, "linear_chrom_overrides", None) or ()) if x}
    for pname, pmeta in (getattr(state, "plasmid_metadata", None) or {}).items():
        if isinstance(pmeta, dict) and pmeta.get("circular") and pname not in live_circ:
            explicit_linear_set.add(str(pname))
    linear_overrides = sorted(ch for ch in explicit_linear_set if ch not in live_circ)

    session = {
        "version": "2.0",  # session file format, not the app version
        "timestamp": timestamp.isoformat(),
        "fiberbrowser_version": _fiberbrowser_version(),
        # The FiberHMM this Browser imports (None when it isn't installed).
        # Deferred to finalize_session_core_io when compute_file_fingerprints=False so state_lock never runs os.stat (R8-M01).
        "fiberhmm_version": _fiberhmm_version() if (compute_file_fingerprints or export_hub_scans) else None,
        "viewport": {
            "chrom": chrom or (state.chroms[0].name if getattr(state, "chroms", None) else "chr1"),
            "start": start if start is not None else 0,
            "end": end if end is not None else 10000,
        },
        "datasets": [
            {
                "id": dataset.id,
                "label": dataset.label,
                # Private materialized read-pool scratch BAMs are never written as session file dependencies.
                "paths": [] if getattr(dataset, "read_pool", None) else [_pp(p) for p in dataset.paths],
                "color": dataset.color,
                "data_type": dataset.data_type,
                "is_remote": dataset.is_remote,
                "layer_type": dataset.layer_type,
                "available_layers": dataset.available_layers,
                "derived_layers": getattr(dataset, "derived_layers", {}),
                "companion_layers": {
                    ck: ([_pp(p) for p in cv] if isinstance(cv, list) else _pp(cv))
                    for ck, cv in (getattr(dataset, "companion_layers", None) or {}).items()
                    if cv
                },
                **({"molecule_groups": [
                        [_pp(p), g]
                        for p, g in (
                            getattr(dataset, "_portable_molecule_groups", [])
                            if getattr(dataset, "read_pool", None)
                            else getattr(dataset, "molecule_groups", [])
                        )
                    ],
                    "joint_dedup": getattr(dataset, "joint_dedup", "off")}
                   if (
                       (getattr(dataset, "_portable_molecule_groups", None) if getattr(dataset, "read_pool", None) else getattr(dataset, "molecule_groups", None))
                       or getattr(dataset, "joint_dedup", "off") != "off"
                   ) else {}),
                # A chemistry chosen in the browser (not saved into the file).
                **_chemistry_override(dataset),
                # A live-lift source view's BAM (shown only in its source view).
                **({"lift_source_of": dataset.lift_source_of} if getattr(dataset, "lift_source_of", None) else {}),
                # Fields a plugin pack keeps for a dataset of its own (rebuilt from them on import).
                **dataset_session_fields(dataset),
            }
            for dataset in [state.datasets[dataset_id] for dataset_id in state.dataset_order]
        ],
        "overlays": [
            {
                "id": overlay_id,
                "label": info["label"],
                "path": _pp(info["path"]),
                "type": info["type"],
                "color": info["color"],
            }
            for overlay_id, info in getattr(state, "modification_overlays", {}).items()
        ],
        "orthogonal_tracks": [
            {
                "path": _pp(track.get("path", "")),
                "label": track.get("label", ""),
                # How it was added, so restoring re-registers it the same way
                # (a BED track stays a BED annotation, a UCSC track keeps its source).
                **{key: track[key] for key in _TRACK_SETTINGS if track.get(key) not in (None, "", [])},
                **(
                    {
                        "format": track["format"],
                        "category": track.get("category"),
                        "counts": track.get("counts"),
                        "threshold": track.get("threshold"),
                        "motif_name": track.get("motif_name"),
                        "motif_type": track.get("motif_type"),
                        "motif_source": track.get("motif_source"),
                        "render_mode": track.get("render_mode"),
                    }
                    if track.get("format") == "custom_motif"
                    else {}
                ),
            }
            for track in getattr(state, "orthogonal_tracks", []) or []
            # A temporary track (a sequence search's hits) lives in this session only.
            if isinstance(track, dict) and not track.get("temporary")
        ],
        "gtf": {
            "loaded": bool(state.gtf_data is not None and (_gtf_path_without_plasmids(state) or getattr(state, "reference_pairs", None))),
            "path": _pp(_gtf_path_without_plasmids(state)),
            "gene_count": len(state.gtf_data.get("transcripts", [])) if state.gtf_data else 0,
        },
        "reference": {
            "genome": getattr(state, "current_genome", None),
            "fasta_path": _pp(getattr(state, "fasta_path", None)),
            **({"pairs": state.reference_pairs} if getattr(state, "reference_pairs", None) else {}),
            # Plasmid maps loaded beside the genome (their sequence and features).
            **({"plasmids": [_pp(p) for p in _plasmid_map_paths(state)]} if _plasmid_map_paths(state) else {}),
            # Which BAM contig is which map (renamed/rotated references, links you confirmed).
            **({"plasmid_links": _plasmid_links(state, cwd=cwd)} if _plasmid_links(state, cwd=cwd) else {}),
            # Explicit user circular/linear topology overrides (R20-H08).
            **({"circular_overrides": user_circular_overrides} if user_circular_overrides else {}),
            **({"linear_overrides": linear_overrides} if linear_overrides else {}),
            # The genome declared for custom FASTAs (an insert's contig...): [{fasta_path, genome}] (paths as
            # values, so relinking a moved FASTA carries its declaration).
            **({"genome_declarations": [{"fasta_path": path, "genome": genome}
                                        for path, genome in sorted(getattr(state, "genome_declarations").items())]}
               if getattr(state, "genome_declarations", None) else {}),
        },
    }

    if include_read_settings:
        from services.read_auxiliary_endpoint import capture_read_settings_snapshot
        session["read_settings"] = capture_read_settings_snapshot(state)

    # Datasets on another assembly with a reference of their own (services/panel_genomes.py).
    from services.panel_genomes import session_export as _panel_genomes_export
    panel_genomes = _panel_genomes_export(state, _pp, include_strict_metadata=strict_panel_metadata)
    if panel_genomes:
        session["panel_genomes"] = panel_genomes

    # Deduplicated cluster pop-out membership payloads (services/read_pools.py). Sessions containing
    # restricted pop-out datasets use format version "2.1" so older clients cannot reopen them as unrestricted parents.
    from services.read_pools import get_pool_record, pool_payload_key, pool_session_payloads
    read_pools = pool_session_payloads(state)
    if read_pools:
        for ds_entry in session["datasets"]:
            if isinstance(ds_entry.get("read_pool"), dict):
                rec = get_pool_record(state, ds_entry["id"])
                if rec is not None:
                    ds_entry["read_pool"]["pool_ref"] = pool_payload_key(rec)
        session["read_pools"] = read_pools
        session["version"] = "2.1"

    # Full pop-out lineage tree (including closed/greyed nodes, folders, notes, window names, and read-ID pools).
    _export_tree_for_session(state, session, already_locked=True, cwd=cwd)

    clustering_data = {}
    for dataset_id, dataset in state.datasets.items():
        has_fit = bool(
            getattr(dataset, "cluster_assignments", None)
            or getattr(dataset, "cluster_fit_id", None)
            or getattr(dataset, "cluster_element_info", None)
            or getattr(dataset, "cluster_model", None)
        )
        if has_fit:
            from services.clustering_endpoint import fit_assignments, refill_snapshot
            element_info = _serialize_cluster_element_info(getattr(dataset, "cluster_element_info", None))
            cluster_model = copy.deepcopy(getattr(dataset, "cluster_model", None))
            refill = refill_snapshot(dataset) if include_refill else None
            clustering_data[dataset_id] = {
                # Fit labels only: keeps fit-only exports & backwards compat while `refill` persists the live layer.
                "assignments": fit_assignments(dataset),
                "peak_regions": getattr(dataset, "cluster_peak_regions", None),
                "feature_settings": copy.deepcopy(getattr(dataset, "cluster_feature_settings", None)),
                # The fit that numbered it: datasets of separate fits never share a cluster order (render_endpoint).
                **({"fit_id": dataset.cluster_fit_id} if getattr(dataset, "cluster_fit_id", None) else {}),
                **({"fit_revision": dataset.cluster_fit_revision} if getattr(dataset, "cluster_fit_revision", None) else {}),
                **({"preparation_sampling": copy.deepcopy(dataset.cluster_preparation_sampling)}
                   if getattr(dataset, "cluster_preparation_sampling", None) else {}),
                **({"is_preview": True} if getattr(dataset, "cluster_is_preview", False) else {}),
                **({"fit_sampled": True} if getattr(dataset, "cluster_fit_sampled", False) else {}),
                **({"element_info": element_info} if element_info is not None else {}),
                **({"cluster_model": cluster_model} if cluster_model is not None else {}),
                **({"refill": refill} if refill is not None else {}),
            }
    if clustering_data:
        session["clustering"] = clustering_data

    if frontend_state:
        if export_hub_scans:
            from services.scan.session import export_scans
            saved_frontend, scan_bundles = export_scans(state, frontend_state)
            session["frontend"] = saved_frontend
            if scan_bundles:
                session["hub_scans"] = scan_bundles
        else:
            session["frontend"] = copy.deepcopy(frontend_state)

    # Completed footprint-class runs the saved classes (and the active view) refer to, frozen into the session:
    # their artifacts are temporary and gone after a restart.
    if pre_exported_consensus is _UNSET_CONSENSUS:
        from services.consensus_workflow import export_session_runs

        consensus_runs = export_session_runs(state, frontend_state or {})
    else:
        consensus_runs = pre_exported_consensus
    if consensus_runs:
        session["consensus_runs"] = consensus_runs
    # Plugin packs add their own parts (their runs, frozen the same way), and say which packs wrote the session.
    # When defer_pack_exports=True (production export/checkpoint/recovery), phase-1 snapshotting already ran under
    # ws_lock BEFORE any panel ref_lock and phase-2 artifact reads/compression run strictly off-lock in
    # finalize_session_core_io (R16-M02).
    if not defer_pack_exports:
        pack_snap = prepare_pack_session_exports(state, frontend_state or {})
        finalize_pack_session_exports(session, pack_snap)

    annotation_state = getattr(state, "annotation_state", None)
    if annotation_state is not None and getattr(annotation_state, "files", None):
        session["annotations"] = {
            "files": [annotation_file.to_dict() for annotation_file in annotation_state.files.values()],
            "enabled_types": dict(annotation_state.enabled_types),
            "confidence_thresholds": dict(annotation_state.confidence_thresholds),
            "type_colors": dict(annotation_state.type_colors),
        }

    if dafc_state is not None and getattr(dafc_state, "cool_file", None):
        session["contact_map"] = {
            "cool_file": _pp(dafc_state.cool_file),
            "bigbed_file": _pp(getattr(dafc_state, "bigbed_file", None)),
            "current_resolution": getattr(dafc_state, "current_resolution", None),
        }

    # Lets a restore on another computer confirm relinked files are the same.
    if compute_file_fingerprints:
        from services.session_files import session_file_fingerprints

        session["file_fingerprints"] = session_file_fingerprints(session)
    return session


_SNAPSHOT_MODULES_WARMED = False


def _warm_snapshot_modules() -> None:
    """Resolve all lazy imports needed during in-memory workspace snapshotting and activation strictly
    BEFORE entering ``state_lock(ws)`` so even the VERY FIRST cold checkpoint/recovery/export/activation
    performs ZERO filesystem module reads under workspace or reference locks (R17-M04, R18-M02)."""
    global _SNAPSHOT_MODULES_WARMED
    if _SNAPSHOT_MODULES_WARMED:
        return
    import version  # noqa: F401
    import plugins.packs as _packs
    _packs.load_packs()
    import plugins.builtin_features  # noqa: F401
    import services.alt_allele  # noqa: F401
    import services.byte_cache  # noqa: F401
    import services.checkpoint_schema  # noqa: F401
    import services.checkpoint_store  # noqa: F401
    import services.chemistry_metadata  # noqa: F401
    import services.clustering_endpoint  # noqa: F401
    import services.consensus_curation  # noqa: F401
    import services.consensus_occupancy  # noqa: F401
    import services.consensus_workflow  # noqa: F401
    import services.genome_loading  # noqa: F401
    import services.hub.assoc  # noqa: F401
    import services.launch_state  # noqa: F401
    import services.library_hooks  # noqa: F401
    import services.lift.registration  # noqa: F401
    import services.meta_locus_jobs  # noqa: F401
    import services.motifs  # noqa: F401
    import services.nuc.jobs  # noqa: F401
    import services.nuc.observations  # noqa: F401
    import services.nuc.sizebytes  # noqa: F401
    import services.panel_genomes  # noqa: F401
    import services.plasmid_maps  # noqa: F401
    import services.plasmid_reconcile  # noqa: F401
    import services.read_auxiliary_endpoint  # noqa: F401
    import services.read_pools  # noqa: F401
    import services.reference_contract  # noqa: F401
    import services.scan.identity  # noqa: F401
    import services.scan.jobs  # noqa: F401
    import services.scan.overlay  # noqa: F401
    import services.scan.registry  # noqa: F401
    import services.scan.session  # noqa: F401
    import services.scan.tables  # noqa: F401
    import services.server_activity  # noqa: F401
    import services.session_files  # noqa: F401
    import services.supplemental_sequences  # noqa: F401
    import services.working_sets  # noqa: F401
    import services.workspace_generation  # noqa: F401
    try:
        import lab.services.accessibility_workflow  # noqa: F401
        import lab.services.accessibility_analysis  # noqa: F401
        import lab.services.region_sync  # noqa: F401
    except ImportError:
        pass
    _SNAPSHOT_MODULES_WARMED = True


def finalize_session_core_io(
    session: dict,
    opened_scans: dict | None = None,
    *,
    consensus_snap: dict | None = None,
    pack_export_snap: dict | None = None,
    panel_gtf_paths: dict[str, str] | None = None,
    strict: bool = False,
) -> dict:
    """Complete ALL off-lock filesystem I/O and compression for a detached session core:
    fiberhmm version, consensus/pack artifact reads & gzip, Hub scan zips, full-body reference
    sequence digest, and file fingerprints (R8-M01, R16-M02, R17-H07, R17-H10)."""
    if session.get("fiberhmm_version") is None:
        session["fiberhmm_version"] = _fiberhmm_version()
    if consensus_snap is not None:
        from services.consensus_workflow import finalize_session_runs_off_lock
        consensus_runs = finalize_session_runs_off_lock(consensus_snap, strict=strict)
        if consensus_runs:
            session["consensus_runs"] = consensus_runs
    if pack_export_snap is not None:
        finalize_pack_session_exports(session, pack_export_snap, strict=strict)
    fe = session.get("frontend")
    if isinstance(fe, dict) and opened_scans is not None:
        from services.scan.session import export_scans_from_snapshot
        saved_frontend, scan_bundles = export_scans_from_snapshot(opened_scans, fe)
        session["frontend"] = saved_frontend
        if scan_bundles:
            session["hub_scans"] = scan_bundles
    from services.session_files import (
        annotation_file_digest,
        fasta_collection_sequence_digest,
        fasta_sequence_digest,
        session_file_fingerprints,
    )
    ref_block = session.get("reference")
    if isinstance(ref_block, dict) and not ref_block.get("sequence_digest"):
        pairs = ref_block.get("pairs")
        fasta_path = ref_block.get("fasta_path")
        if isinstance(pairs, list) and pairs:
            seq_dig = fasta_collection_sequence_digest(pairs)
            if seq_dig:
                ref_block["sequence_digest"] = seq_dig
            elif strict:
                from services.checkpoint_schema import CheckpointRefusalError
                raise CheckpointRefusalError(
                    "unstable_dependency_file",
                    "Could not compute verified reference collection sequence digest.",
                    remediation="Ensure all reference FASTA files are readable and stable on disk, then retry.",
                    status_code=409,
                    category="integrity",
                )
        elif isinstance(fasta_path, str) and fasta_path and "://" not in fasta_path:
            seq_dig = fasta_sequence_digest(fasta_path)
            if seq_dig:
                ref_block["sequence_digest"] = seq_dig
            elif strict:
                from services.checkpoint_schema import CheckpointRefusalError
                raise CheckpointRefusalError(
                    "unstable_dependency_file",
                    f"Could not compute verified reference sequence digest for {fasta_path!r}.",
                    remediation="Ensure the reference FASTA file is readable and stable on disk, then retry.",
                    status_code=409,
                    category="integrity",
                )
    # R19-H09 / R20-H09: Compute verified sequence_digest and annotation_digest off-lock for
    # panel references on strict exact captures / v3 exports (preserving standard v2 schema on ordinary exports!).
    if strict:
        pg_blk = session.get("panel_genomes")
        if isinstance(pg_blk, dict) and isinstance(pg_blk.get("contexts"), dict):
            from plugins.packs import pack_rebuilds_reference
            for gkey, gsrc in pg_blk["contexts"].items():
                if not isinstance(gsrc, dict):
                    continue
                if pack_rebuilds_reference("panel_genome", str(gkey), gsrc):
                    continue
                if not gsrc.get("sequence_digest"):
                    pfa = gsrc.get("fasta_path")
                    if isinstance(pfa, str) and pfa and "://" not in pfa and gsrc.get("has_fasta", True):
                        pdig = fasta_sequence_digest(pfa)
                        if pdig:
                            gsrc["sequence_digest"] = pdig
                        else:
                            from services.checkpoint_schema import CheckpointRefusalError
                            raise CheckpointRefusalError(
                                "unstable_dependency_file",
                                f"Could not compute verified panel reference sequence digest for {pfa!r}.",
                                remediation="Ensure all panel reference FASTA files are readable and stable on disk, then retry.",
                                status_code=409,
                                category="integrity",
                            )
                if not gsrc.get("annotation_digest"):
                    pgtf = gsrc.get("gtf_path") or (panel_gtf_paths or {}).get(str(gkey))
                    if isinstance(pgtf, str) and pgtf and "://" not in pgtf and os.path.isfile(pgtf):
                        gdig = annotation_file_digest(pgtf)
                        if gdig:
                            gsrc["annotation_digest"] = gdig
                        elif gsrc.get("gtf_path"):
                            from services.checkpoint_schema import CheckpointRefusalError
                            raise CheckpointRefusalError(
                                "unstable_dependency_file",
                                f"Could not compute verified panel annotation digest for {pgtf!r}.",
                                remediation="Ensure all panel GTF annotation files are readable and stable on disk, then retry.",
                                status_code=409,
                                category="integrity",
                            )
    session["file_fingerprints"] = session_file_fingerprints(session)
    return session


MAX_SESSION_EXPORT_JSON_BYTES = 195 * 1024 * 1024  # Safely below the 200 MiB read_session_file cap


def _serialize_session_export_bytes(payload: dict) -> bytes:
    """Serialize session export JSON in the worker thread (off the asyncio event loop) with NaN safety."""
    import json
    import math

    def _clean(obj):
        if isinstance(obj, float):
            return None if (math.isnan(obj) or math.isinf(obj)) else obj
        if isinstance(obj, dict):
            return {k: _clean(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [_clean(v) for v in obj]
        return obj

    return json.dumps(_clean(payload), ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_session_export_envelope(
    session: dict,
    req,
    *,
    timestamp: datetime,
    include_checkpoints: bool = False,
    bundle: dict | None = None,
    active_cp_id: str | None = None,
) -> dict:
    """Wrap an already-finalized session core (and optional pre-exported project bundle) into export bytes (M01)."""
    if include_checkpoints:
        from services.checkpoint_schema import CheckpointRefusalError
        assert bundle is not None
        fe = req.frontend_state if isinstance(req.frontend_state, dict) else {}
        envelope = {
            "version": "3.0",
            "timestamp": timestamp.isoformat(),
            "fiberbrowser_version": _fiberbrowser_version(),
            "fiberhmm_version": _fiberhmm_version(),
            "project": {
                "id": bundle["project_id"],
                "name": fe.get("sessionName") or None,
                "active_checkpoint_id": active_cp_id,
                "limits": bundle["limits"],
            },
            "active": session,
            "checkpoints": {
                "schema": "fiberbrowser.checkpoints.v1",
                "entries": bundle["entries"],
            },
            "objects": bundle["objects"],
            "thumbnails": bundle["thumbnails"],
        }
        body_bytes = _serialize_session_export_bytes(envelope)
        if len(body_bytes) > MAX_SESSION_EXPORT_JSON_BYTES:
            raise CheckpointRefusalError(
                "session_export_too_large",
                f"Complete v3.0 session export ({len(body_bytes)} bytes) exceeds the {MAX_SESSION_EXPORT_JSON_BYTES}-byte file size limit.",
                remediation="Delete unused checkpoints or export the current view without checkpoints.",
                details={"serialized_bytes": len(body_bytes), "limit": MAX_SESSION_EXPORT_JSON_BYTES},
                status_code=413,
                category="storage",
            )
        return {
            "session": envelope,
            "body_bytes": body_bytes,
            "filename": f'fiberhmm_session_{timestamp.strftime("%Y%m%d_%H%M%S")}.json',
        }
    body_bytes = _serialize_session_export_bytes(session)
    return {
        "session": session,
        "body_bytes": body_bytes,
        "filename": f'fiberhmm_session_{timestamp.strftime("%Y%m%d_%H%M%S")}.json',
    }


def build_session_export_for_request(
    state,
    req,
    *,
    now: datetime | None = None,
    dafc_state=None,
    request=None,
    panel_key=None,
    orig_ctx=None,
) -> dict:
    """Build a complete session export payload from frontend and server state with ZERO disk I/O under ``state_lock`` (M01, H04)."""
    from services.checkpoint_schema import CheckpointRefusalError, check_mode_allowed
    from services.checkpoints import _resolve_cold_reattach_off_lock
    from services.genome_loading import reference_lock, state_lock
    from services.reference_contract import require_active_reference
    from services.scan.session import snapshot_opened_scans
    from services.workspace_generation import (
        WorkspaceReplacedError,
        active_checkpoint_id,
        check_request_generation,
        workspace_generation,
        workspace_project_epoch,
        workspace_project_id,
    )

    timestamp = now or datetime.now(timezone.utc)
    ws = workspace_state(state)
    if panel_key is None:
        panel_key = getattr(state, "__dict__", {}).get("_genome_key")
    if orig_ctx is None and panel_key is not None:
        orig_ctx = getattr(state, "__dict__", {}).get("_genome_context")
    include_checkpoints = bool(getattr(req, "include_checkpoints", False))
    if include_checkpoints:
        check_mode_allowed(request=request)
        _resolve_cold_reattach_off_lock(ws)

    # Warm all lazy snapshot modules & capture cwd BEFORE entering state_lock(ws) (zero cold module I/O or os.getcwd() under lock, R17-M04, R20-M01).
    _warm_snapshot_modules()
    export_cwd = os.getcwd()
    panel_gtf_paths: dict[str, str] | None = None
    # 1) Capture ONLY in-memory state under state_lock(ws) (and reference_lock(export_state) ONLY when distinct, R13-L01).
    from contextlib import nullcontext
    ws_lock = state_lock(ws)
    with ws_lock:
        check_request_generation(ws, context="Export session")
        if panel_key is not None:
            from services.panel_genomes import contexts as panel_contexts, genome_view
            live_ctx = panel_contexts(ws).get(panel_key)
            if live_ctx is None or (orig_ctx is not None and live_ctx is not orig_ctx):
                raise CheckpointRefusalError(
                    "workspace_replaced",
                    f"Panel genome context {panel_key!r} is no longer active on this workspace.",
                    remediation="Reload the panel and retry exporting.",
                    status_code=409,
                    category="conflict",
                )
            export_state = genome_view(ws, panel_key)
        else:
            export_state = ws
        ref_snap = None
        # R15-M04 / R16-M02: Snapshot ALL Rank-2 workflow & scan state (consensus, Hub scans, plugin packs
        # including accessibility_workflow) purely in-memory BEFORE acquiring Rank-3 panel reference_lock!
        # Canonical lock hierarchy: Rank 1 state_lock -> Rank 2 workflow/scan locks -> Rank 3 panel ref_lock.
        # ZERO filesystem reads or compression occur under ANY of these locks; all I/O runs in finalize_session_core_io.
        # R19-H06: For exact v3 export (include_checkpoints=True), enforce live-workspace exact
        # eligibility BEFORE build_session_core omits temporary tracks or ignores nuc_active!
        if include_checkpoints:
            from services.checkpoint_schema import check_live_workspace_exact_eligibility_locked
            check_live_workspace_exact_eligibility_locked(ws, dafc_state=dafc_state)
            from services.panel_genomes import snapshot_panel_gtf_paths_locked
            panel_gtf_paths = snapshot_panel_gtf_paths_locked(ws)
        from services.consensus_workflow import snapshot_session_runs_locked as snapshot_consensus_runs_locked
        consensus_snap = snapshot_consensus_runs_locked(ws, req.frontend_state or {})
        opened_scans = snapshot_opened_scans(ws)
        pack_export_snap = prepare_pack_session_exports(ws, req.frontend_state or {}, strict=include_checkpoints)
        ref_lock = reference_lock(export_state)
        with (nullcontext() if ref_lock is ws_lock else ref_lock):
            if request is not None:
                from services.reference_contract import snapshot_reference_fields_locked
                ref_snap = snapshot_reference_fields_locked(export_state)
            snap_gen = workspace_generation(ws)
            snap_pid = workspace_project_id(ws, create=include_checkpoints)
            snap_epoch = workspace_project_epoch(ws)
            snap_active_cp = active_checkpoint_id(ws)
            export_has_sig_tags = any(
                bool(getattr(d, "has_signal_tags", False) or getattr(d, "signal_tags", False))
                for d in (getattr(ws, "datasets", None) or {}).values()
            )
            session = build_session_core(
                export_state,
                chrom=req.chrom,
                start=req.start,
                end=req.end,
                frontend_state=req.frontend_state,
                now=timestamp,
                dafc_state=dafc_state,
                export_hub_scans=False,
                compute_file_fingerprints=False,
                pre_exported_consensus=None,
                defer_pack_exports=True,
                cwd=export_cwd,
                strict_panel_metadata=include_checkpoints,
            )

    # 2) Validate active reference (may stat FASTA), finalize workflow/pack artifacts, Hub scan zips,
    #    file fingerprints, and v3 bundle strictly OUTSIDE state_lock(ws) & panel ref_lock (R8-M01, R16-M02).
    if request is not None and ref_snap is not None:
        from services.reference_contract import require_active_reference_from_snapshot
        require_active_reference_from_snapshot(request, *ref_snap)
    finalize_session_core_io(
        session,
        opened_scans,
        consensus_snap=consensus_snap,
        pack_export_snap=pack_export_snap,
        panel_gtf_paths=panel_gtf_paths,
        strict=include_checkpoints,
    )
    if include_checkpoints:
        # R19-H06: Validate the finalized v3 active session against the EXACT SAME structural and
        # serialized exact-eligibility checks enforced by v3 import so v3 export can NEVER produce
        # an unimportable file or silently strip unsupported state!
        from services.checkpoint_schema import check_serialized_session_eligibility
        v3_struct_err = _validate_active_session_structure(
            session,
            validate_hub=True,
            datasets_have_signal_tags=export_has_sig_tags,
        )
        if v3_struct_err:
            raise CheckpointRefusalError(
                "corrupt_session",
                f"Cannot export exact v3 session: {v3_struct_err}",
                status_code=409,
                category="validation",
            )
        check_serialized_session_eligibility(
            session,
            session.get("frontend") if isinstance(session.get("frontend"), dict) else None,
            state=ws,
            check_live_active=True,
        )
    bundle = None
    if include_checkpoints:
        from services.checkpoint_store import CheckpointStore
        bundle = CheckpointStore(snap_pid).export_project_bundle()

    # 3) Brief O(1) coherence re-verification under state_lock(ws) (ZERO disk I/O).
    with state_lock(ws):
        if workspace_generation(ws) != snap_gen:
            raise WorkspaceReplacedError(snap_gen, workspace_generation(ws), "Workspace was replaced while exporting session.")
        if include_checkpoints and (
            workspace_project_id(ws, create=False) != snap_pid
            or workspace_project_epoch(ws) != snap_epoch
        ):
            raise CheckpointRefusalError(
                "project_switched",
                "Workspace project changed while exporting session with checkpoints.",
                remediation="Retry exporting in the current project.",
                status_code=409,
                category="conflict",
            )
        if panel_key is not None:
            from services.panel_genomes import contexts as panel_contexts
            live_ctx = panel_contexts(ws).get(panel_key)
            if live_ctx is None or (orig_ctx is not None and live_ctx is not orig_ctx):
                raise CheckpointRefusalError(
                    "workspace_replaced",
                    f"Panel genome context {panel_key!r} changed while exporting session.",
                    remediation="Reload the panel and retry exporting.",
                    status_code=409,
                    category="conflict",
                )

    return build_session_export_envelope(
        session,
        req,
        timestamp=timestamp,
        include_checkpoints=include_checkpoints,
        bundle=bundle,
        active_cp_id=snap_active_cp,
    )


# Track settings a session keeps (not the loaded data: BED intervals, motif PSSMs).
_TRACK_SETTINGS = ("format", "render_mode", "track_type", "category", "ucsc_genome", "ucsc_track", "filter_names")


def _plasmid_map_paths(state) -> list[str]:
    """Source files of the plasmid maps loaded as supplemental references."""
    paths = []
    for meta in (getattr(state, "plasmid_metadata", None) or {}).values():
        path = (meta or {}).get("path")
        if (meta or {}).get("source") == "plasmid_map" and path and path not in paths:
            paths.append(path)
    return paths


def _plasmid_links(state, *, cwd: str | None = None) -> list[dict]:
    from services.plasmid_reconcile import session_links
    links = session_links(state, cwd=cwd)
    for link in links:
        link["map_path"] = _portable_path(link.get("map_path"), cwd=cwd)
        link["paths"] = [_portable_path(p, cwd=cwd) for p in link.get("paths") or []]
    return links


def _gtf_path_without_plasmids(state):
    """The GTF path, without the plasmid maps whose features were merged into it
    (those are saved, and restored, as plasmids)."""
    gtf_path = getattr(state, "gtf_path", None)
    plasmids = set(_plasmid_map_paths(state))
    if not gtf_path or not plasmids:
        return gtf_path
    parts = [p for p in str(gtf_path).split(os.pathsep) if p and p not in plasmids]
    return os.pathsep.join(parts) or None


def _restore_plasmids(state, paths, results: dict) -> None:
    """Load the session's plasmid maps after its reference (a FASTA load clears them)."""
    if not paths:
        return
    from routers.genome import _load_plasmid_into_state, _parse_map
    from services.local_paths import source_ref_access_error
    from services.remote_sources import is_browsable_ref

    for path in paths:
        try:
            if path and is_browsable_ref(path):
                # A map on a cluster or bucket: the same access check and
                # cached copy as opening it from the sidebar.
                problem = source_ref_access_error(path, expected="file")
                if problem:
                    raise FileNotFoundError(problem)
            elif not path or not os.path.isfile(path):
                raise FileNotFoundError(f"Plasmid map not found: {path}")
            _load_plasmid_into_state(state, _parse_map(path), path)
            results.setdefault("plasmids_restored", []).append(path)
        except Exception as exc:
            results.setdefault("plasmids_failed", []).append({"path": path, "error": str(exc)})


def _replace_reference(state, session: dict) -> None:
    """A session that records its reference replaces the current one.

    Exported sessions always carry `reference` and `gtf` (empty when none was
    loaded), so importing one without a FASTA or GTF must not keep the previous
    session's: its sequence and genes would sit beside unrelated reads. Older
    sessions without those keys keep the current reference. The chromosome list
    is rebuilt from the session's datasets (and FASTA, when it has one).
    """
    if "reference" not in session and "gtf" not in session:
        return
    fasta = getattr(state, "fasta", None)
    try:
        for name, value in (
            ("fasta", None), ("fasta_path", None), ("fasta_error", None),
            ("gtf_data", None), ("gtf_path", None), ("current_genome", None),
            ("reference_pairs", None), ("plasmid_sequences", {}), ("plasmid_metadata", {}),
            ("circular_chroms", {}), ("linear_chrom_overrides", set()), ("chroms", []), ("chrom_map", {}), ("genome_declarations", {}),
        ):
            setattr(state, name, value)
    except PermissionError:
        return  # a shared reference on a public server stays as it is
    # Never the template's handle (a sandbox may borrow it).
    if fasta is not None and fasta is not getattr(state.__dict__.get("_template"), "fasta", None):
        try:
            fasta.close()
        except Exception:
            pass


def import_session_for_request(
    state,
    req,
    *,
    dafc_state=None,
    expected_project_id: Optional[str] = None,
) -> dict:
    """Restore browser state from a session import request (v1/v2/v3).

    A session is a whole workspace: a request scoped to a panel genome (``panel_genome=``, a view) imports into
    its workspace, never through the view (that took the context's lock and then the workspace's, inverting the
    hierarchy).

    Both legacy v1/v2 and v3.0 session imports validate upfront BEFORE mutating any live state, stage
    reconstructed resources into an isolated candidate ``BrowserState`` OUTSIDE ``state_lock(state)``,
    and commit atomically under ``state_lock(state)`` so malformed inputs, failing loads, or stale
    generations never partially destroy live workspace state or hold ``state_lock`` across disk I/O (H10, M01).
    """
    from services.checkpoint_schema import CheckpointRefusalError
    from services.checkpoints import (
        _build_candidate_state,
        _commit_candidate_into_workspace,
        _dispose_candidate_state,
        _live_mutation_signature_locked,
        _require_project_binding_locked,
    )
    from services.genome_loading import state_lock
    from services.workspace_generation import (
        check_request_generation,
        workspace_generation,
        workspace_project_epoch,
        workspace_project_id,
    )
    from state.browser_state import BrowserState

    state = workspace_state(state)
    raw = getattr(req, "session", None)
    if isinstance(raw, dict) and raw.get("version") == "3.0":
        return _import_v3_session_transactional(
            state,
            req,
            dafc_state=dafc_state,
            expected_project_id=expected_project_id,
        )

    # Validate legacy v1/v2 input upfront BEFORE acquiring lock or touching live state (H10, R8-H01, R8-H12).
    if not isinstance(raw, dict) or not raw:
        return {"success": False, "error": "Empty session data"}
    raw_version = raw.get("version", "1.0")
    if raw_version not in ("1.0", "2.0", "2.1"):
        return {"success": False, "error": f"Unsupported session version: {raw_version}"}
    type_err = validate_session_top_level_types(raw)
    if type_err:
        raise CheckpointRefusalError(
            "corrupt_session",
            type_err,
            status_code=400,
            category="validation",
        )
    # Normalize legacy `tracks` alias into `orthogonal_tracks` upfront so missing legacy track
    # declarations are NEVER silently ignored during reconstruction or verification (R11-H05).
    if isinstance(raw.get("tracks"), list) and raw["tracks"]:
        raw = copy.deepcopy(raw)
        merged_tracks = list(raw.get("orthogonal_tracks") or [])
        merged_tracks.extend(raw["tracks"])
        raw["orthogonal_tracks"] = merged_tracks
        raw.pop("tracks", None)
    # Validate frontend_state structure upfront so malformed frontend (e.g. panels: 1 / panels: null)
    # never commits a destructive replacement (R10-H01, R11-H07, R11-H08).
    raw_ds_ids_for_fe = {
        str(ds.get("id") or f"imported_{idx}")
        for idx, ds in enumerate(raw.get("datasets") or [])
        if isinstance(ds, dict)
    }
    from services.checkpoint_schema import check_serialized_session_eligibility, validate_frontend_state_types
    fe_err = validate_frontend_state_types(
        raw.get("frontend"),
        check_gallery_completeness=True,
        session_dataset_ids=raw_ds_ids_for_fe,
        session_viewport=raw.get("viewport") if isinstance(raw.get("viewport"), dict) else None,
    )
    if fe_err:
        raise CheckpointRefusalError(
            "corrupt_session",
            fe_err,
            status_code=400,
            category="validation",
        )
    if bool(getattr(req, "strict_exact_eligibility", False)):
        check_serialized_session_eligibility(
            raw,
            raw.get("frontend") if isinstance(raw.get("frontend"), dict) else None,
            check_live_active=False,
        )
        struct_err = validate_session_structure(raw, validate_consensus=False)
        if struct_err:
            raise CheckpointRefusalError(
                "corrupt_session",
                f"Session contains invalid or inconsistent resource declarations: {struct_err}",
                status_code=400,
                category="validation",
            )
    # Validate gtf.loaded consistency: if gtf.loaded is True (without reference pairs), path must be declared (R10-H01).
    raw_gtf = raw.get("gtf")
    raw_ref = raw.get("reference")
    has_ref_pairs = isinstance(raw_ref, dict) and isinstance(raw_ref.get("pairs"), list) and len(raw_ref["pairs"]) > 0
    if isinstance(raw_gtf, dict) and raw_gtf.get("loaded") is True and not has_ref_pairs:
        gpath = raw_gtf.get("path")
        if not isinstance(gpath, str) or not gpath.strip():
            raise CheckpointRefusalError(
                "corrupt_session",
                "Session declares gtf.loaded=true without a reconstruction path.",
                status_code=400,
                category="validation",
            )
    # Validate legacy resource declarations upfront (R8-H01): non-pack, non-restorer datasets
    # MUST declare non-empty string paths; overlays/tracks/annotations must be well-formed dicts.
    declared_ds_ids: set[str] = set()
    if isinstance(raw.get("datasets"), list):
        for idx, ds in enumerate(raw["datasets"]):
            if not isinstance(ds, dict):
                raise CheckpointRefusalError(
                    "corrupt_session",
                    f"Malformed dataset entry at index {idx}: expected an object.",
                    status_code=400,
                    category="validation",
                )
            declared_ds_ids.add(str(ds.get("id") or f"imported_{idx}"))
            if restorer_for(ds) is None and not ds.get("pack"):
                paths = ds.get("paths")
                if (
                    not isinstance(paths, list)
                    or len(paths) == 0
                    or any(not isinstance(p, str) or not p.strip() for p in paths)
                ):
                    raise CheckpointRefusalError(
                        "corrupt_session",
                        f"Dataset entry {ds.get('id', idx)!r} must declare non-empty source paths.",
                        status_code=400,
                        category="validation",
                    )
    # Validate clustering nested types & dataset membership upfront so malformed or dangling legacy clustering
    # never commits a destructive replacement (H10, R10-H01).
    if isinstance(raw.get("clustering"), dict):
        for ds_id, cdata in raw["clustering"].items():
            if not isinstance(ds_id, str) or not isinstance(cdata, dict):
                raise CheckpointRefusalError(
                    "corrupt_session",
                    f"Malformed clustering entry for {ds_id!r}: expected an object.",
                    status_code=400,
                    category="validation",
                )
            if ds_id not in declared_ds_ids:
                raise CheckpointRefusalError(
                    "corrupt_session",
                    f"Clustering entry references dataset {ds_id!r} absent from session datasets.",
                    status_code=400,
                    category="validation",
                )
            if "assignments" in cdata and cdata["assignments"] is not None:
                if not isinstance(cdata["assignments"], dict) or any(
                    not isinstance(rk, str) or isinstance(cv, bool) or not isinstance(cv, int)
                    for rk, cv in cdata["assignments"].items()
                ):
                    raise CheckpointRefusalError(
                        "corrupt_session",
                        f"Malformed clustering.{ds_id}.assignments: expected integer cluster ids.",
                        status_code=400,
                        category="validation",
                    )
            if "refill" in cdata and cdata["refill"] is not None:
                refill = cdata["refill"]
                if not isinstance(refill, dict):
                    raise CheckpointRefusalError(
                        "corrupt_session",
                        f"Malformed clustering.{ds_id}.refill: expected an object.",
                        status_code=400,
                        category="validation",
                    )
                wc = refill.get("working_count")
                if wc is not None and (isinstance(wc, bool) or not isinstance(wc, int)):
                    raise CheckpointRefusalError(
                        "corrupt_session",
                        f"Malformed clustering.{ds_id}.refill.working_count: expected an integer.",
                        status_code=400,
                        category="validation",
                    )

    if isinstance(state, BrowserState):
        from services.checkpoints import (
            _resolve_cold_reattach_off_lock,
            _workspace_is_empty_locked,
            _ws_owner_id,
            workspace_tx_lock,
        )
        from services.checkpoint_store import CheckpointStore, new_project_id
        from services.runtime import current_workspace_id
        import secrets as _secrets

        _warm_snapshot_modules()
        _resolve_cold_reattach_off_lock(state, expected_project_id=expected_project_id)
        with state_lock(state):
            _require_project_binding_locked(state, expected_project_id)
            check_request_generation(state, context="Import session")
            base_gen = workspace_generation(state)
            init_pid = workspace_project_id(state, create=False)
            init_epoch = workspace_project_epoch(state)
            base_mutation_sig = _live_mutation_signature_locked(state)
            workspace_was_empty = _workspace_is_empty_locked(state, dafc_state)
            # Check independent-workspace shared contact map policy upfront (R8-H03).
            loaded_cool_init = getattr(dafc_state, "cool_file", None) if dafc_state is not None else None
            if current_workspace_id() is not None and (raw.get("contact_map") or loaded_cool_init):
                raise CheckpointRefusalError(
                    "unsupported_shared_contact_map",
                    "Cannot import a session affecting a shared contact map in an independent workspace.",
                    remediation="Unload the shared contact map or import in the main workspace.",
                )
            # Snapshot matching-digest completed consensus jobs ONLY (R8-H02):
            # - Identical-digest live jobs may be reused in-place on save-and-reopen.
            # - Replaced live jobs' artifact directories are strictly protected during staging
            #   so an aborted/superseded import NEVER deletes live artifacts!
            existing_cw_jobs = {}
            protected_cw_dirs: set[str] = set()
            if "consensus_workflow_jobs" in state.__dict__ and isinstance(raw.get("consensus_runs"), dict):
                from services.consensus_workflow import (
                    _live_job_payload_digest,
                    _session as _cw_session,
                    session_run_ids,
                )
                raw_runs_by_id = {
                    str(r.get("job_id")): r
                    for r in (raw["consensus_runs"].get("runs") or [])
                    if isinstance(r, dict) and r.get("job_id")
                }
                wanted_cw = session_run_ids(raw)
                if wanted_cw:
                    cw_jobs, cw_lock = _cw_session(state)
                    with cw_lock:
                        for jid in wanted_cw:
                            job_obj = cw_jobs.get(jid)
                            if job_obj and job_obj.get("status") == "complete":
                                adir = job_obj.get("artifact_dir")
                                if adir:
                                    protected_cw_dirs.add(str(adir))
                                saved_dig = (raw_runs_by_id.get(jid) or {}).get("digest")
                                if saved_dig:
                                    try:
                                        if _live_job_payload_digest(job_obj) == saved_dig:
                                            existing_cw_jobs[jid] = job_obj
                                    except Exception:
                                        pass
                                else:
                                    existing_cw_jobs[jid] = job_obj

        # Pin caller-supplied safety backup protection token across legacy session replacement (R10-H05, R11-H04, R11-M02).
        imp_prot_tok = getattr(req, "protection_token", None)
        imp_op_id = f"imp:{_secrets.token_urlsafe(10)}"
        imp_owner_id = _ws_owner_id(state)
        imp_prot_store: Optional[CheckpointStore] = None
        imp_claimed_tok: Optional[str] = None
        candidate = None
        committed = False
        try:
            if imp_prot_tok and init_pid:
                imp_prot_store = CheckpointStore(init_pid)
                p_st = imp_prot_store.claim_protection_token(
                    imp_prot_tok,
                    op_id=imp_op_id,
                    ttl_seconds=None,
                    expected_target_id=None,
                    expected_owner_ws_id=imp_owner_id,
                    expected_owner_epoch=init_epoch,
                    expected_owner_generation=base_gen,
                    expected_mutation_sig=base_mutation_sig,
                )
                if p_st != "ok":
                    err_code = (
                        "workspace_mutated" if p_st == "mutated"
                        else ("reservation_expired" if p_st == "expired" else "protection_token_in_use")
                    )
                    raise CheckpointRefusalError(
                        err_code,
                        "Safety backup protection token expired, workspace mutated after backup, or token is already in use.",
                        status_code=409,
                        category="conflict",
                    )
                imp_claimed_tok = str(imp_prot_tok)

            candidate = _build_candidate_state(state)
            if protected_cw_dirs:
                candidate._consensus_protected_artifact_dirs = protected_cw_dirs
            if existing_cw_jobs:
                import threading
                candidate.consensus_workflow_jobs = dict(existing_cw_jobs)
                candidate.consensus_workflow_lock = threading.RLock()
                candidate.consensus_workflow_active = None
            try:
                restore_result = restore_session_into_state(
                    candidate,
                    copy.deepcopy(raw),
                    path_mapping=getattr(req, "path_mapping", None),
                    dafc_state=None,
                    bump_generation=False,
                    min_read_settings_revision=0,
                    is_staged_candidate=True,
                    strict_reference_identity=bool(
                        getattr(req, "strict_reference_identity", False)
                        or getattr(req, "strict_exact_eligibility", False)
                    ),
                )
            except CheckpointRefusalError:
                raise
            except Exception as exc:
                raise CheckpointRefusalError(
                    "corrupt_session",
                    f"Could not import session: {exc}",
                    status_code=400,
                    category="validation",
                ) from exc
            if not isinstance(restore_result, dict) or not restore_result.get("success", True):
                return restore_result

            # Strict candidate verification for legacy imports (R8-H01, R9-H01, R10-H01):
            # Refuse destructive replacement whenever ANY declared dependency fails, errors, or is skipped
            # (datasets, missing packs, overlays, tracks, annotations, derived/companion layers, hub scans,
            # plasmids/links, pairs, panel genomes, consensus/accessibility runs, fasta, gtf, contact map).
            res_buckets = restore_result.get("results") or {}
            core_failures = {
                k: v
                for k, v in res_buckets.items()
                if v and (
                    k.endswith("_failed")
                    or k.endswith("_error")
                    or k in ("datasets_skipped", "missing_packs", "pack_errors")
                )
            }
            if core_failures:
                # Preserve existing empty-workspace pop-out read-pool tamper & stale-consensus diagnostic contracts
                # WITHOUT ever permitting destructive replacement of a non-empty live workspace!
                raw_ds_by_id = {
                    str(d.get("id")): d
                    for d in (raw.get("datasets") or [])
                    if isinstance(d, dict) and d.get("id") is not None
                }
                only_read_pool_ds_failed = (
                    set(core_failures.keys()) == {"datasets_failed"}
                    and all(
                        isinstance(f, dict)
                        and isinstance(raw_ds_by_id.get(str(f.get("id")), {}).get("read_pool"), dict)
                        for f in core_failures["datasets_failed"]
                    )
                )
                only_stale_consensus_runs = (
                    set(core_failures.keys()) == {"consensus_runs_failed"}
                    and all(
                        isinstance(msg, str) and "source files changed" in msg
                        for msg in core_failures["consensus_runs_failed"]
                    )
                )
                if workspace_was_empty and only_read_pool_ds_failed:
                    # Keep diagnostic-only response strictly separate from successful activation (R11-H05).
                    return {**restore_result, "success": False, "activated": False}
                allow_incomplete_consensus = bool(getattr(req, "allow_incomplete_consensus", False))
                if workspace_was_empty and only_stale_consensus_runs and not allow_incomplete_consensus:
                    # R14-M03: Never silently activate an incomplete workspace when frozen consensus runs
                    # failed due to changed source files unless caller explicitly opts in. Return an
                    # unactivated diagnostic response leaving generation and live workspace untouched!
                    return {
                        **restore_result,
                        "success": True,
                        "activated": False,
                        "incomplete_consensus_runs": True,
                        "verification_backend": {
                            "verified": False,
                            "mismatches": list(core_failures.get("consensus_runs_failed") or []),
                        },
                    }
                if not (workspace_was_empty and only_stale_consensus_runs and allow_incomplete_consensus):
                    raise CheckpointRefusalError(
                        "session_import_failed",
                        "Session import failed to reconstruct declared dependencies and was aborted without changing the workspace.",
                        remediation="Check missing or changed dependency files and relink before importing.",
                        status_code=400,
                        category="validation",
                        details={"failures": core_failures},
                    )

            contact_map = restore_result.get("contact_map")
            staged_cm = None
            from services.checkpoints import (
                _dispose_staged_contact_map,
                _stage_contact_map,
                _validate_staged_candidate,
            )
            if isinstance(contact_map, dict) and contact_map and not contact_map.get("cool_file"):
                raise CheckpointRefusalError(
                    "incomplete_contact_map",
                    "Session declares contact_map fields without a valid cool_file path.",
                    remediation="Provide a valid cool_file path or remove the incomplete contact_map declaration.",
                    status_code=400,
                    category="validation",
                    details={"contact_map": contact_map},
                )
            if isinstance(contact_map, dict) and contact_map.get("cool_file"):
                cool_f = str(contact_map["cool_file"])
                if not is_url(cool_f) and not os.path.isfile(cool_f):
                    raise CheckpointRefusalError(
                        "session_import_failed",
                        f"Session contact map file not found: {cool_f!r}",
                        remediation="Relink or restore the missing contact map file before importing.",
                        status_code=400,
                        category="validation",
                        details={"contact_map": contact_map},
                    )
                if dafc_state is not None:
                    staged_cm = _stage_contact_map(contact_map, dafc_state)
                else:
                    # Validate resolution availability even without attached dafc_state container.
                    req_res = contact_map.get("current_resolution")
                    if req_res is not None and cool_f.endswith(".mcool"):
                        try:
                            import h5py as _h5py
                            from services.cooler_open import mcool_resolutions
                            avail_res = mcool_resolutions(cool_f, _h5py)
                            if isinstance(req_res, bool) or not isinstance(req_res, int) or int(req_res) not in avail_res:
                                raise CheckpointRefusalError(
                                    "contact_map_resolution_unavailable",
                                    f"Requested contact map resolution {req_res!r} is unavailable in {cool_f!r}.",
                                    status_code=400,
                                    category="validation",
                                )
                        except CheckpointRefusalError:
                            raise
                        except Exception:
                            pass
            else:
                loaded_map = getattr(dafc_state, "cool_file", None) if dafc_state is not None else None
                staged_cm = (
                    {"action": "clear"}
                    if (loaded_map and not _same_contact_map(contact_map, loaded_map))
                    else {
                        "action": "keep",
                        "expected_cool_file": loaded_map,
                        "expected_bigbed_file": getattr(dafc_state, "bigbed_file", None) if dafc_state is not None else None,
                        "expected_resolution": getattr(dafc_state, "current_resolution", None) if dafc_state is not None else None,
                    }
                )

            payload_shim = {
                "session": raw,
                "panel_read_scopes": {},
                "workspace_view": (raw.get("frontend") or {}).get("workspaceView")
                if isinstance(raw.get("frontend"), dict) else None,
            }
            # Share the exact same candidate verification used by checkpoint/v3 restores (R10-H01, R11-H05).
            # Even when an empty workspace reports stale consensus_runs_failed, still verify ALL other
            # declared resources (datasets, tracks, overlays, companions, plasmids, reference, etc.).
            legacy_strict_ref = bool(
                getattr(req, "strict_reference_identity", False)
                or getattr(req, "strict_exact_eligibility", False)
            )
            if workspace_was_empty and bool(core_failures):
                sanitized_session = {k: v for k, v in raw.items() if k != "consensus_runs"}
                sanitized_res = {
                    **restore_result,
                    "results": {k: v for k, v in (restore_result.get("results") or {}).items() if k != "consensus_runs_failed"},
                    "effective_session": {
                        k: v for k, v in (restore_result.get("effective_session") or raw).items()
                        if k != "consensus_runs"
                    },
                }
                verification = _validate_staged_candidate(
                    candidate,
                    {**payload_shim, "session": sanitized_session},
                    sanitized_res,
                    require_strict_reference_identity=legacy_strict_ref,
                )
            else:
                verification = _validate_staged_candidate(
                    candidate,
                    payload_shim,
                    restore_result,
                    require_strict_reference_identity=legacy_strict_ref,
                )
            # Design §11.1 / R8-M12: legacy v1/v2 migration starts a fresh empty project
            # (when import_checkpoints is not explicitly disabled) while retaining any previous
            # project intact on disk for recovery.
            want_legacy_fresh_project = bool(getattr(req, "import_checkpoints", True))
            legacy_fresh_pid = new_project_id() if want_legacy_fresh_project else None
            imp_prot_specs = (
                [(imp_prot_store, imp_claimed_tok, imp_op_id, None, imp_owner_id, init_epoch)]
                if (imp_prot_store is not None and imp_claimed_tok is not None)
                else None
            )
            is_incomplete_consensus = bool(
                workspace_was_empty
                and bool(core_failures)
                and bool((restore_result.get("results") or {}).get("consensus_runs_failed"))
            )
            if is_incomplete_consensus and isinstance(verification, dict):
                verification = copy.deepcopy(verification)
                verification["verified"] = False
                mism = list(verification.get("mismatches") or [])
                mism.extend(str(m) for m in (restore_result.get("results") or {}).get("consensus_runs_failed") or [])
                verification["mismatches"] = mism
            require_empty = bool(getattr(req, "require_empty_workspace", False))
            try:
                from services.workspace_generation import begin_workspace_publication, end_workspace_publication
                with workspace_tx_lock(state):
                    begin_workspace_publication(state)
                    try:
                        hydration = _commit_candidate_into_workspace(
                            state,
                            candidate,
                            record=None,
                            payload=payload_shim,
                            restore_result=restore_result,
                            verification=verification,
                            expected_base_generation=base_gen,
                            expected_mutation_sig=base_mutation_sig,
                            expected_project_id=init_pid,
                            expected_project_epoch=init_epoch,
                            check_project_id_strict=True,
                            verify_protection_tokens=imp_prot_specs,
                            require_empty_workspace=require_empty,
                            dafc_state=dafc_state,
                            staged_contact_map=staged_cm,
                            project_id_override=legacy_fresh_pid,
                            active_checkpoint_override=None,
                            allow_shared_contact_map=False,
                            extra_hydration_fields=(
                                {"incomplete_consensus_runs": True} if is_incomplete_consensus else None
                            ),
                        )
                    finally:
                        end_workspace_publication(state)
                committed = True
            except BaseException:
                _dispose_staged_contact_map(staged_cm)
                raise
            hydration["message"] = restore_result.get("message") or hydration.get("message", "")
            hydration["results"] = restore_result.get("results") or {}
            if restore_result.get("reference_sequence_digest"):
                hydration["reference_sequence_digest"] = restore_result["reference_sequence_digest"]
            elif isinstance(hydration.get("results"), dict) and hydration["results"].get("reference_sequence_digest"):
                hydration["reference_sequence_digest"] = hydration["results"]["reference_sequence_digest"]
            if is_incomplete_consensus:
                hydration["incomplete_consensus_runs"] = True
            return hydration
        finally:
            if not committed and candidate is not None:
                _dispose_candidate_state(candidate, state)
            if imp_prot_store is not None and imp_claimed_tok is not None:
                imp_prot_store.release_protection_token(
                    imp_claimed_tok,
                    op_id=imp_op_id,
                    expected_owner_ws_id=imp_owner_id,
                )

    with state_lock(state):
        _require_project_binding_locked(state, expected_project_id)
        check_request_generation(state, context="Import session")
        res = _import_session(state, req, dafc_state=dafc_state)
    # Signal superseded bridge ops & dispose stale prepared entries AFTER releasing state_lock (R5-9, R5-8).
    if isinstance(res, dict):
        cleanup = res.pop("_bridge_cleanup", None)
        if cleanup is not None:
            events, stale_prepared = cleanup
            for ev in events:
                try:
                    ev.set()
                except Exception:
                    pass
            if stale_prepared:
                from services.checkpoints import _dispose_prepared_items
                _dispose_prepared_items(stale_prepared, state)
    return res


def workspace_state(state):
    """The workspace a request's state belongs to: a panel genome's view resolves to its base state."""
    base = getattr(state, "__dict__", {}).get("_genome_base")
    return base if base is not None else state


def validate_read_settings_block(rs) -> Optional[str]:
    """Strictly validate nested read_settings fields before storage, staging, or restore (R8-H12)."""
    if rs is None:
        return None
    if not isinstance(rs, dict):
        return "Malformed session field 'read_settings': expected an object"
    if "quality_filters" in rs and rs["quality_filters"] is not None:
        qf = rs["quality_filters"]
        if isinstance(qf, dict):
            if "set" in qf and qf["set"] is not None and not isinstance(qf["set"], bool):
                return "Malformed read_settings.quality_filters.set: expected a boolean"
            raw_filters = qf.get("filters")
            if raw_filters is not None and not isinstance(raw_filters, list):
                return "Malformed read_settings.quality_filters.filters: expected a list"
        elif isinstance(qf, list):
            raw_filters = qf
        else:
            return "Malformed read_settings.quality_filters: expected an object or list"
        for idx, item in enumerate(raw_filters or []):
            if not isinstance(item, dict):
                return f"Malformed read_settings.quality_filters.filters[{idx}]: expected an object"
            if "min_value" in item and item["min_value"] is not None:
                mv = item["min_value"]
                if isinstance(mv, bool) or not isinstance(mv, int) or mv < 0:
                    return f"Malformed read_settings.quality_filters.filters[{idx}].min_value: expected a non-negative integer"
            if "layer" in item and item["layer"] is not None and not isinstance(item["layer"], str):
                return f"Malformed read_settings.quality_filters.filters[{idx}].layer: expected a string"
            if "quality_name" in item and item["quality_name"] is not None and not isinstance(item["quality_name"], str):
                return f"Malformed read_settings.quality_filters.filters[{idx}].quality_name: expected a string"
    if "legacy_layer_inference" in rs and rs["legacy_layer_inference"] is not None:
        lli = rs["legacy_layer_inference"]
        if not isinstance(lli, dict):
            return "Malformed read_settings.legacy_layer_inference: expected an object"
        for bk in ("enabled", "set"):
            if bk in lli and lli[bk] is not None and not isinstance(lli[bk], bool):
                return f"Malformed read_settings.legacy_layer_inference.{bk}: expected a boolean"
        if "nuc_min_size" in lli and lli["nuc_min_size"] is not None:
            nms = lli["nuc_min_size"]
            if isinstance(nms, bool) or not isinstance(nms, int) or nms < 0:
                return "Malformed read_settings.legacy_layer_inference.nuc_min_size: expected a non-negative integer"
    if "read_end_footprints" in rs and rs["read_end_footprints"] is not None:
        ref = rs["read_end_footprints"]
        if not isinstance(ref, dict):
            return "Malformed read_settings.read_end_footprints: expected an object"
        for bk in ("hide_short", "set"):
            if bk in ref and ref[bk] is not None and not isinstance(ref[bk], bool):
                return f"Malformed read_settings.read_end_footprints.{bk}: expected a boolean"
        for ik in ("min_bp", "max_end_gap_bp"):
            if ik in ref and ref[ik] is not None:
                iv = ref[ik]
                if isinstance(iv, bool) or not isinstance(iv, int) or iv < 0:
                    return f"Malformed read_settings.read_end_footprints.{ik}: expected a non-negative integer"
    return None


def validate_session_top_level_types(active_session) -> Optional[str]:
    if not isinstance(active_session, dict) or not active_session:
        return "Empty or malformed active session data"
    version = active_session.get("version", "1.0")
    if not isinstance(version, str) or version not in ("1.0", "2.0", "2.1"):
        return f"Unsupported session version: {version}"
    for list_key in ("datasets", "overlays", "orthogonal_tracks", "tracks"):
        if list_key in active_session and not isinstance(active_session[list_key], list):
            return f"Malformed session field '{list_key}': expected a list"
    for dict_key in (
        "viewport", "gtf", "reference", "frontend", "clustering", "annotations",
        "panel_genomes", "consensus_runs", "contact_map", "read_settings",
    ):
        if dict_key in active_session and active_session[dict_key] is not None and not isinstance(active_session[dict_key], dict):
            return f"Malformed session field '{dict_key}': expected an object"
    for ov_idx, ov in enumerate(active_session.get("overlays") or []):
        if not isinstance(ov, dict) or not isinstance(ov.get("path"), str) or not ov["path"].strip():
            return f"Malformed overlays[{ov_idx}]: expected an object with a non-empty path"
    for tk_key in ("orthogonal_tracks", "tracks"):
        for tk_idx, tr in enumerate(active_session.get(tk_key) or []):
            if not isinstance(tr, dict) or not isinstance(tr.get("path"), str) or not tr["path"].strip():
                return f"Malformed {tk_key}[{tk_idx}]: expected an object with a non-empty path"
    cr_block = active_session.get("consensus_runs")
    if isinstance(cr_block, dict) and "runs" in cr_block and cr_block["runs"] is not None:
        if not isinstance(cr_block["runs"], list) or any(not isinstance(r, dict) for r in cr_block["runs"]):
            return "Malformed consensus_runs.runs: expected a list of objects"
    ref_block = active_session.get("reference")
    if isinstance(ref_block, dict):
        if "plasmids" in ref_block and ref_block["plasmids"] is not None:
            if not isinstance(ref_block["plasmids"], list) or any(not isinstance(p, str) or not p.strip() for p in ref_block["plasmids"]):
                return "Malformed reference.plasmids: expected a list of non-empty path strings"
        if "pairs" in ref_block and ref_block["pairs"] is not None:
            if not isinstance(ref_block["pairs"], list) or any(not isinstance(p, dict) for p in ref_block["pairs"]):
                return "Malformed reference.pairs: expected a list of objects"
        if "plasmid_links" in ref_block and ref_block["plasmid_links"] is not None:
            raw_links = ref_block["plasmid_links"]
            if not isinstance(raw_links, list):
                return "Malformed reference.plasmid_links: expected a list of objects"
            for lidx, lk in enumerate(raw_links):
                if not isinstance(lk, dict):
                    return f"Malformed reference.plasmid_links[{lidx}]: expected an object"
                if not isinstance(lk.get("contig"), str) or not lk["contig"].strip():
                    return f"Malformed reference.plasmid_links[{lidx}].contig: expected a non-empty string"
                lpaths = lk.get("paths")
                if not isinstance(lpaths, list) or not lpaths or any(not isinstance(p, str) or not p.strip() for p in lpaths):
                    return f"Malformed reference.plasmid_links[{lidx}].paths: expected a non-empty list of path strings"
                if not (isinstance(lk.get("map_path"), str) and lk["map_path"].strip()) and not (isinstance(lk.get("map_chrom"), str) and lk["map_chrom"].strip()):
                    return f"Malformed reference.plasmid_links[{lidx}]: expected map_path or map_chrom"
                if "offset" in lk and lk["offset"] is not None and (isinstance(lk["offset"], bool) or not isinstance(lk["offset"], int)):
                    return f"Malformed reference.plasmid_links[{lidx}].offset: expected an integer"
    rs_err = validate_read_settings_block(active_session.get("read_settings"))
    if rs_err:
        return rs_err
    from services.session_files import validate_read_pool_structures
    rp_err = validate_read_pool_structures(active_session)
    if rp_err:
        return rp_err
    vp = active_session.get("viewport")
    if isinstance(vp, dict):
        if "chrom" in vp and vp["chrom"] is not None and not isinstance(vp["chrom"], str):
            return "Malformed viewport.chrom: expected a string"
        for ck in ("start", "end"):
            if ck in vp and vp[ck] is not None and (isinstance(vp[ck], bool) or not isinstance(vp[ck], int)):
                return f"Malformed viewport.{ck}: expected an integer"
    cm = active_session.get("contact_map")
    if isinstance(cm, dict):
        for ck in ("cool_file", "bigbed_file", "path"):
            if ck in cm and cm[ck] is not None and not isinstance(cm[ck], str):
                return f"Malformed contact_map.{ck}: expected a string"
    pg = active_session.get("panel_genomes")
    if isinstance(pg, dict):
        for sub_key in ("contexts", "datasets", "assignments", "loci"):
            if sub_key in pg and pg[sub_key] is not None and not isinstance(pg[sub_key], dict):
                return f"Malformed panel_genomes.{sub_key}: expected an object"
    ann = active_session.get("annotations")
    if isinstance(ann, dict) and "files" in ann and ann["files"] is not None and not isinstance(ann["files"], list):
        return "Malformed annotations.files: expected a list"
    fe = active_session.get("frontend")
    if isinstance(fe, dict):
        if "footprintGroups" in fe and fe["footprintGroups"] is not None and not isinstance(fe["footprintGroups"], list):
            return "Malformed frontend.footprintGroups: expected a list"
        if "featureHub" in fe and fe["featureHub"] is not None and not isinstance(fe["featureHub"], dict):
            return "Malformed frontend.featureHub: expected an object"
        if "hubScans" in fe and fe["hubScans"] is not None and not isinstance(fe["hubScans"], list):
            return "Malformed frontend.hubScans: expected a list"
    return None


def validate_session_structure(
    active_session,
    *,
    validate_consensus: bool = True,
    validate_hub: bool = False,
    datasets_have_signal_tags: Optional[bool] = None,
) -> Optional[str]:
    type_err = validate_session_top_level_types(active_session)
    if type_err:
        return type_err

    # Require valid identities and reconstructable sources for every declared resource before publication.
    seen_ds_ids: set[str] = set()
    for idx, ds in enumerate(active_session.get("datasets") or []):
        if not isinstance(ds, dict):
            return f"Malformed dataset entry at index {idx}: expected an object"
        did = ds.get("id")
        if not isinstance(did, str) or not did.strip():
            return f"Dataset entry at index {idx} is missing a valid id"
        if did in seen_ds_ids:
            return f"Duplicate dataset id '{did}' in session"
        seen_ds_ids.add(did)
        paths = ds.get("paths")
        has_paths = (
            isinstance(paths, list)
            and len(paths) > 0
            and all(isinstance(p, str) and bool(p.strip()) for p in paths)
        )
        has_restorer = restorer_for(ds) is not None
        if not has_paths and not has_restorer:
            return f"Dataset '{did}' is missing reconstructable source paths"

    seen_ov_ids: set[str] = set()
    for idx, ov in enumerate(active_session.get("overlays") or []):
        if not isinstance(ov, dict):
            return f"Malformed overlay entry at index {idx}: expected an object"
        oid = ov.get("id")
        opath = ov.get("path")
        if not isinstance(oid, str) or not oid.strip() or not isinstance(opath, str) or not opath.strip():
            return f"Overlay entry at index {idx} is missing a valid id or path"
        if oid in seen_ov_ids:
            return f"Duplicate overlay id '{oid}' in session"
        seen_ov_ids.add(oid)

    for idx, tr in enumerate(active_session.get("orthogonal_tracks") or []):
        if not isinstance(tr, dict):
            return f"Malformed track entry at index {idx}: expected an object"
        tpath = tr.get("path")
        if not isinstance(tpath, str) or not tpath.strip():
            return f"Track entry at index {idx} is missing a valid path"
        if tpath.startswith("motif://") and tr.get("format") == "custom_motif":
            counts = tr.get("counts")
            if not isinstance(counts, dict) or not all(base in counts for base in "ACGT"):
                return f"Custom motif track at index {idx} is missing valid A/C/G/T counts"

    ann = active_session.get("annotations")
    if isinstance(ann, dict) and "files" in ann:
        if not isinstance(ann["files"], list):
            return "Malformed annotations.files: expected a list"
        seen_ann_ids: set[str] = set()
        for idx, af in enumerate(ann["files"]):
            if not isinstance(af, dict) or not isinstance(af.get("path"), str) or not af["path"].strip():
                return f"Annotation file entry at index {idx} is missing a valid path"
            raw_aid = af.get("id", "annotation")
            if not isinstance(raw_aid, str) or not raw_aid.strip():
                return f"Annotation file entry at index {idx} has an invalid id"
            if raw_aid in seen_ann_ids:
                return f"Duplicate annotation file id '{raw_aid}' in session"
            seen_ann_ids.add(raw_aid)

    ref = active_session.get("reference")
    pair_annotations: list[str] = []
    has_plasmids = False
    if isinstance(ref, dict):
        if "genome" in ref and ref["genome"] is not None:
            if not isinstance(ref["genome"], str) or not ref["genome"].strip():
                return "Malformed reference.genome: expected a non-empty string"
        if ref.get("fasta_path") is not None and (not isinstance(ref.get("fasta_path"), str) or not ref["fasta_path"].strip()):
            return "Malformed reference.fasta_path: expected a non-empty string"
        if "pairs" in ref and ref["pairs"] is not None:
            if not isinstance(ref["pairs"], list):
                return "Malformed reference.pairs: expected a list"
            for idx, pair in enumerate(ref["pairs"]):
                if not isinstance(pair, dict):
                    return f"Malformed reference pair at index {idx}: expected an object"
                pf = pair.get("fasta")
                if not isinstance(pf, str) or not pf.strip():
                    return f"Reference pair at index {idx} is missing a valid fasta path"
                pa = pair.get("annotation")
                if pa is not None:
                    if not isinstance(pa, str) or not pa.strip():
                        return f"Reference pair at index {idx} has an invalid annotation path"
                    pair_annotations.append(pa)
        if "plasmids" in ref and ref["plasmids"] is not None:
            if not isinstance(ref["plasmids"], list):
                return "Malformed reference.plasmids: expected a list"
            for idx, pl in enumerate(ref["plasmids"]):
                if not isinstance(pl, str) or not pl.strip():
                    return f"Malformed reference.plasmids entry at index {idx}: expected a non-empty string"
            has_plasmids = len(ref["plasmids"]) > 0
        for topo_key in ("circular_overrides", "linear_overrides"):
            if topo_key in ref and ref[topo_key] is not None:
                if not isinstance(ref[topo_key], list):
                    return f"Malformed reference.{topo_key}: expected a list"
                for idx, ch_name in enumerate(ref[topo_key]):
                    if not isinstance(ch_name, str) or not ch_name.strip():
                        return f"Malformed reference.{topo_key}[{idx}]: expected a non-empty string"
        circ_ov_set = set(ref.get("circular_overrides") or ())
        lin_ov_set = set(ref.get("linear_overrides") or ())
        if circ_ov_set & lin_ov_set:
            return f"Conflicting reference circular_overrides and linear_overrides for: {sorted(circ_ov_set & lin_ov_set)!r}"

    gtf = active_session.get("gtf")
    if isinstance(gtf, dict):
        gpath = gtf.get("path")
        if gpath is not None and (not isinstance(gpath, str) or not gpath.strip()):
            return "Malformed gtf.path: expected a non-empty string"
        gloaded = gtf.get("loaded")
        if gloaded is not None and not isinstance(gloaded, bool):
            return "Malformed gtf.loaded: expected a boolean"
        gcount = gtf.get("gene_count")
        if gcount is not None and (isinstance(gcount, bool) or not isinstance(gcount, int) or gcount < 0):
            return "Malformed gtf.gene_count: expected a non-negative integer"
        declares_gtf = bool(gloaded is True or (isinstance(gcount, int) and gcount > 0))
        if declares_gtf and not gpath and not pair_annotations and not has_plasmids:
            return "Session declares loaded GTF/genes without a reconstructable GTF path"

    # Cross-validate clustering targets & nested structures against declared datasets (H1).
    clustering = active_session.get("clustering")
    if isinstance(clustering, dict):
        for ds_id, cdata in clustering.items():
            if not isinstance(ds_id, str) or not ds_id.strip():
                return "Malformed clustering entry: dataset key must be a non-empty string"
            if ds_id not in seen_ds_ids:
                return f"Clustering entry references undeclared dataset '{ds_id}'"
            if not isinstance(cdata, dict):
                return f"Malformed clustering entry for dataset '{ds_id}': expected an object"
            if "assignments" in cdata and cdata["assignments"] is not None:
                assigns = cdata["assignments"]
                if not isinstance(assigns, dict):
                    return f"Malformed clustering.{ds_id}.assignments: expected an object"
                for rk, cv in assigns.items():
                    if not isinstance(rk, str) or isinstance(cv, bool) or not isinstance(cv, int):
                        return f"Malformed clustering.{ds_id}.assignments entry for '{rk}': expected integer cluster id"
            if "refill" in cdata and cdata["refill"] is not None:
                refill = cdata["refill"]
                if not isinstance(refill, dict):
                    return f"Malformed clustering.{ds_id}.refill: expected an object"
                fit_map = cdata.get("assignments")
                if not isinstance(fit_map, dict) or len(fit_map) == 0:
                    return f"Incomplete clustering.{ds_id}.refill: requires non-empty base fit assignments"
                # R16-H05 / R16-H06: Require explicit working_read_ids list (never infer from fit_map on empty {}),
                # allow explicitly empty completed working cohorts (working_read_ids=[], working_count=0, added_assignments={}),
                # and enforce bidirectional membership between working_read_ids and added_assignments!
                if "working_read_ids" not in refill or not isinstance(refill["working_read_ids"], list):
                    return f"Incomplete clustering.{ds_id}.refill: missing required working_read_ids list"
                raw_wids = refill["working_read_ids"]
                if any(not isinstance(x, str) or not x for x in raw_wids):
                    return f"Malformed clustering.{ds_id}.refill.working_read_ids: expected a list of non-empty strings"
                if len(set(raw_wids)) != len(raw_wids):
                    return f"Invalid clustering.{ds_id}.refill.working_read_ids: contains duplicate read IDs"
                wids_set = set(raw_wids)
                added_map: dict[str, int] = {}
                if "added_assignments" in refill and refill["added_assignments"] is not None:
                    added = refill["added_assignments"]
                    if not isinstance(added, dict):
                        return f"Malformed clustering.{ds_id}.refill.added_assignments: expected an object"
                    for rk, cv in added.items():
                        if not isinstance(rk, str) or not rk or isinstance(cv, bool) or not isinstance(cv, int):
                            return f"Malformed clustering.{ds_id}.refill.added_assignments entry for '{rk}': expected integer cluster id"
                        if rk in fit_map and int(fit_map[rk]) != int(cv):
                            return (
                                f"Inconsistent clustering.{ds_id}.refill.added_assignments[{rk!r}]: "
                                f"conflicts with base fit assignment ({fit_map[rk]} != {cv})"
                            )
                        if rk not in wids_set:
                            return (
                                f"Inconsistent clustering.{ds_id}.refill.added_assignments[{rk!r}]: "
                                "added read is not present in working_read_ids"
                            )
                        added_map[rk] = int(cv)
                for rid in raw_wids:
                    if rid not in fit_map and rid not in added_map:
                        return (
                            f"Inconsistent clustering.{ds_id}.refill.working_read_ids: read {rid!r} "
                            "is present in neither base assignments nor added_assignments"
                        )
                if "working_count" in refill and refill["working_count"] is not None:
                    if isinstance(refill["working_count"], bool) or not isinstance(refill["working_count"], int) or refill["working_count"] < 0:
                        return f"Malformed clustering.{ds_id}.refill.working_count: expected a non-negative integer"
                    if int(refill["working_count"]) != len(raw_wids):
                        return (
                            f"Inconsistent clustering.{ds_id}.refill.working_count: "
                            f"{refill['working_count']} does not match working_read_ids length ({len(raw_wids)})"
                        )
                if "chrom" in refill and refill["chrom"] is not None and (not isinstance(refill["chrom"], str) or not refill["chrom"].strip()):
                    return f"Malformed clustering.{ds_id}.refill.chrom: expected a non-empty string"
                for ck in ("start", "end"):
                    if ck in refill and refill[ck] is not None and (isinstance(refill[ck], bool) or not isinstance(refill[ck], int)):
                        return f"Malformed clustering.{ds_id}.refill.{ck}: expected an integer"
                if refill.get("start") is not None and refill.get("end") is not None and int(refill["start"]) > int(refill["end"]):
                    return f"Malformed clustering.{ds_id}.refill: start ({refill['start']}) > end ({refill['end']})"
                if "max_distance" in refill and refill["max_distance"] is not None:
                    md = refill["max_distance"]
                    if isinstance(md, bool) or not isinstance(md, (int, float)) or not math.isfinite(md) or float(md) < 0:
                        return f"Malformed clustering.{ds_id}.refill.max_distance: expected a non-negative finite number"
            if "element_info" in cdata and cdata["element_info"] is not None and not isinstance(cdata["element_info"], dict):
                return f"Malformed clustering.{ds_id}.element_info: expected an object"
            if "cluster_model" in cdata and cdata["cluster_model"] is not None and not isinstance(cdata["cluster_model"], dict):
                return f"Malformed clustering.{ds_id}.cluster_model: expected an object"

    # Cross-validate panel_genomes contexts and dataset assignments (rejects dangling refs & malformed structures).
    pg = active_session.get("panel_genomes")
    if isinstance(pg, dict) and pg:
        contexts = pg.get("contexts")
        if contexts is not None and not isinstance(contexts, dict):
            return "Malformed panel_genomes.contexts: expected an object"
        ctx_map = contexts if isinstance(contexts, dict) else {}
        for gkey, source in ctx_map.items():
            if not isinstance(gkey, str) or not gkey.strip() or not isinstance(source, dict):
                return f"Malformed panel_genomes context '{gkey}': expected an object"
            if not any(source.get(k) for k in ("genome_id", "fasta_path", "contigs", "pack", "built_by")):
                return f"Panel genome context '{gkey}' has no reconstructable reference source"
        pg_ds = pg.get("datasets")
        if pg_ds is not None and not isinstance(pg_ds, dict):
            return "Malformed panel_genomes.datasets: expected an object"
        pg_assigns = pg.get("assignments")
        if pg_assigns is not None and not isinstance(pg_assigns, dict):
            return "Malformed panel_genomes.assignments: expected an object"
        for mapping in (pg_ds or {}, pg_assigns or {}):
            for did, gkey in mapping.items():
                if not isinstance(did, str) or did not in seen_ds_ids:
                    return f"Panel genome assignment references undeclared dataset '{did}'"
                if not isinstance(gkey, str) or gkey not in ctx_map:
                    return f"Panel genome assignment for '{did}' references unknown context '{gkey}'"

    # Validate active consensus_runs strictly so missing active runs / unsupported schemas never silently drop!
    if validate_consensus:
        from services.checkpoint_schema import validate_consensus_runs_block
        cr_err = validate_consensus_runs_block(
            active_session,
            active_session.get("frontend") if isinstance(active_session.get("frontend"), dict) else None,
            check_live_active=False,
        )
        if cr_err is not None:
            return cr_err[0]
    if validate_hub:
        from services.checkpoint_schema import validate_embedded_hub_scans_contract
        hub_err = validate_embedded_hub_scans_contract(active_session)
        if hub_err is not None:
            return hub_err
    # Validate frontend_state structure, panel stateKeys, savedClusterRefills, and Gallery completeness (R14-H11..R17-H06).
    from services.checkpoint_schema import validate_frontend_state_types
    fe_err = validate_frontend_state_types(
        active_session.get("frontend"),
        check_gallery_completeness=True,
        session_dataset_ids=seen_ds_ids,
        session_viewport=active_session.get("viewport") if isinstance(active_session.get("viewport"), dict) else None,
        datasets_have_signal_tags=datasets_have_signal_tags,
    )
    if fe_err:
        return fe_err
    return None


_validate_active_session_structure = validate_session_structure


def _import_v3_session_transactional(
    state,
    req,
    *,
    dafc_state=None,
    expected_project_id: Optional[str] = None,
) -> dict:
    """All-or-nothing staged import for v3.0 session envelopes (with optional checkpoints)."""
    from services.checkpoint_schema import CheckpointRefusalError, check_mode_allowed
    from services.checkpoint_store import (
        CheckpointStore,
        _remove_staging_dir,
        new_project_id,
        record_project_in_index,
        remove_project_from_index,
    )
    from services.checkpoints import (
        _BRIDGE_LOCK,
        _build_candidate_state,
        _commit_candidate_into_workspace,
        _dispose_candidate_state,
        _dispose_prepared_items,
        _dispose_staged_contact_map,
        _is_main_workspace,
        _live_mutation_signature_locked,
        _require_project_binding_locked,
        _runtime_bucket,
        _stage_contact_map,
        _validate_staged_candidate,
    )
    from services.genome_loading import state_lock
    from services.workspace_generation import (
        check_request_generation,
        workspace_generation,
        workspace_project_epoch,
        workspace_project_id,
    )

    raw = req.session
    active_session = raw.get("active") if isinstance(raw, dict) else None
    struct_err = _validate_active_session_structure(active_session, validate_hub=True)
    if struct_err:
        raise CheckpointRefusalError(
            "corrupt_session",
            struct_err,
            status_code=400,
            category="validation",
        )
    # R15-H09: Enforce exact Phase 2/3 eligibility (refuse meta-locus, live-lift, remote sources, etc.)
    # on v3 active sessions just like checkpoints!
    from services.checkpoint_schema import check_serialized_session_eligibility
    check_serialized_session_eligibility(
        active_session,
        active_session.get("frontend") if isinstance(active_session.get("frontend"), dict) else None,
        check_live_active=False,
    )

    # Validate ALL v3 envelope top-level fields BEFORE staging or publishing anything!
    raw_project = raw.get("project")
    if raw_project is not None and not isinstance(raw_project, dict):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            "Session file 'project' section must be an object.",
            status_code=400,
            category="validation",
        )
    project_meta = raw_project if isinstance(raw_project, dict) else {}

    from services.checkpoints import _resolve_cold_reattach_off_lock, _ws_owner_id
    import secrets as _secrets
    _warm_snapshot_modules()
    _resolve_cold_reattach_off_lock(state, expected_project_id=expected_project_id)
    with state_lock(state):
        _require_project_binding_locked(state, expected_project_id)
        check_request_generation(state, context="Import session")
        base_gen = workspace_generation(state)
        init_pid = workspace_project_id(state, create=False)
        init_epoch = workspace_project_epoch(state)
        base_mutation_sig = _live_mutation_signature_locked(state)

    # Pin caller-supplied safety backup protection token across v3 session replacement
    # INSIDE the release-protected try/finally so ANY early refusal releases the token immediately (R10-H05, R11-H04, R11-M02)!
    v3_prot_tok = getattr(req, "protection_token", None)
    v3_op_id = f"v3imp:{_secrets.token_urlsafe(10)}"
    v3_owner_id = _ws_owner_id(state)
    v3_prot_store: Optional[CheckpointStore] = None
    v3_claimed_tok: Optional[str] = None
    want_checkpoints = bool(getattr(req, "import_checkpoints", True))
    store: Optional[CheckpointStore] = None
    staged_project: Optional[dict] = None
    saved_active_cp: Optional[str] = None
    empty_v3_project_id: Optional[str] = None
    candidate = None
    staged_cm = None
    published_project = False
    publishing_guard_active = False
    committed = False
    try:
        if v3_prot_tok and init_pid:
            v3_prot_store = CheckpointStore(init_pid)
            p_st = v3_prot_store.claim_protection_token(
                v3_prot_tok,
                op_id=v3_op_id,
                ttl_seconds=None,
                expected_target_id=None,
                expected_owner_ws_id=v3_owner_id,
                expected_owner_epoch=init_epoch,
                expected_owner_generation=base_gen,
                expected_mutation_sig=base_mutation_sig,
            )
            if p_st != "ok":
                err_code = (
                    "workspace_mutated" if p_st == "mutated"
                    else ("reservation_expired" if p_st == "expired" else "protection_token_in_use")
                )
                raise CheckpointRefusalError(
                    err_code,
                    "Safety backup protection token expired, workspace mutated after backup, or token is already in use.",
                    status_code=409,
                    category="conflict",
                )
            v3_claimed_tok = str(v3_prot_tok)

        if want_checkpoints:
            cp_block = raw.get("checkpoints")
            if cp_block is not None and (not isinstance(cp_block, dict) or not isinstance(cp_block.get("entries"), list)):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    "Session file checkpoints section is malformed.",
                )
            raw_objects = raw.get("objects")
            if raw_objects is not None and not isinstance(raw_objects, dict):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    "Session file 'objects' section must be an object.",
                )
            raw_thumbs = raw.get("thumbnails")
            if raw_thumbs is not None and not isinstance(raw_thumbs, dict):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    "Session file 'thumbnails' section must be an object.",
                )
            entries = cp_block.get("entries") if isinstance(cp_block, dict) else None
            objects = raw_objects if isinstance(raw_objects, dict) else {}
            thumbnails = raw_thumbs if isinstance(raw_thumbs, dict) else {}
            if isinstance(entries, list) and len(entries) > 0:
                check_mode_allowed()
                fresh_pid = new_project_id()
                store = CheckpointStore(fresh_pid)
                # Stage into a hidden directory OUTSIDE state_lock with durable .activating_project.json
                # marker so crash before activation deterministically cleans it up on restart (R11-H03).
                staged_project = store.stage_import_project_bundle(
                    entries=entries,
                    objects=objects,
                    thumbnails=thumbnails,
                    limits=project_meta.get("limits") if isinstance(project_meta.get("limits"), dict) else None,
                    defer_manifest=False,
                    write_activating_marker=True,
                )
                cand_active = project_meta.get("active_checkpoint_id")
                if isinstance(cand_active, str) and cand_active in set(staged_project["checkpoint_ids"]):
                    saved_active_cp = cand_active
            else:
                # Design §11.1 / R8-M12: importing a v3 session with an empty checkpoint collection
                # initializes a fresh empty project instead of retaining the previous project's history.
                empty_v3_project_id = new_project_id()

        # Normalize legacy `tracks` alias on v3 active session too (R11-H05).
        if isinstance(active_session.get("tracks"), list) and active_session["tracks"]:
            active_session = copy.deepcopy(active_session)
            merged_v3_tracks = list(active_session.get("orthogonal_tracks") or [])
            merged_v3_tracks.extend(active_session["tracks"])
            active_session["orthogonal_tracks"] = merged_v3_tracks
            active_session.pop("tracks", None)

        candidate = _build_candidate_state(state)
        try:
            restore_result = restore_session_into_state(
                candidate,
                copy.deepcopy(active_session),
                path_mapping=getattr(req, "path_mapping", None),
                dafc_state=None,
                bump_generation=False,
                min_read_settings_revision=0,
                is_staged_candidate=True,
                strict_reference_identity=bool(
                    getattr(req, "strict_reference_identity", False)
                    or getattr(req, "strict_exact_eligibility", False)
                ),
            )
        except CheckpointRefusalError:
            raise
        except Exception as exc:
            raise CheckpointRefusalError(
                "corrupt_session",
                f"Could not reconstruct active session from v3.0 file: {exc}",
                status_code=400,
                category="validation",
            ) from exc

        payload_shim = {
            "session": active_session,
            "panel_read_scopes": {},
            "workspace_view": (active_session.get("frontend") or {}).get("workspaceView")
            if isinstance(active_session.get("frontend"), dict) else None,
        }
        # Strict candidate verification BEFORE publishing project or mutating live state:
        # refuses missing/failed datasets, fasta/gtf errors, order mismatch, pool/cluster mismatch.
        verification = _validate_staged_candidate(candidate, payload_shim, restore_result)
        staged_cm = _stage_contact_map(restore_result.get("contact_map"), dafc_state)

        # Coordinated 3-phase transactional commit (M01, R8-H04..R14-H05, R14-M02, R14-M08):
        # Phase A: Enter publication gate (masks status/heartbeat AND blocks concurrent mutations)
        #          and validate ALL preconditions BEFORE irreversible disk finalization.
        # Phase B: Publish & durably finalize staged project on disk (keep_hidden=True) OFF state_lock(state).
        #          If BOTH manifest write & committed marker fail (e.g. ENOSPC), live workspace was NEVER
        #          mutated and remains 100% accessible on base_gen!
        # Phase C: Sample authoritative active checkpoint metadata + manifest revision, execute pure
        #          in-memory live workspace swap, reveal project, and publish complete hydration.
        from services.checkpoints import (
            _publish_deferred_hydration,
            _workspace_is_empty_locked,
            workspace_tx_lock,
        )
        from services.workspace_generation import (
            begin_workspace_publication,
            checkpoint_revision,
            current_manifest_revision,
            end_workspace_publication,
        )
        require_empty_v3 = bool(getattr(req, "require_empty_workspace", False))
        v3_prot_specs = (
            [(v3_prot_store, v3_claimed_tok, v3_op_id, None, v3_owner_id, init_epoch)]
            if (v3_prot_store is not None and v3_claimed_tok is not None)
            else None
        )
        with workspace_tx_lock(state):
            begin_workspace_publication(state)
            try:
                for ps_v, pt_v, pop_v, ptarget_v, powner_v, pepoch_v in (v3_prot_specs or []):
                    if not ps_v.is_protection_token_active(
                        pt_v,
                        op_id=pop_v,
                        expected_target_id=ptarget_v,
                        expected_owner_ws_id=powner_v,
                        expected_owner_epoch=pepoch_v,
                        expected_owner_generation=base_gen,
                        expected_mutation_sig=base_mutation_sig,
                    ):
                        raise CheckpointRefusalError(
                            "reservation_expired",
                            "Safety checkpoint protection expired, superseded, or workspace mutated before activation.",
                            remediation="Create a fresh safety checkpoint and retry.",
                            status_code=409,
                            category="conflict",
                        )
                with state_lock(state):
                    check_request_generation(state, context="Import session")
                    if workspace_generation(state) != base_gen:
                        from services.workspace_generation import WorkspaceReplacedError
                        raise WorkspaceReplacedError(base_gen, workspace_generation(state))
                    if _live_mutation_signature_locked(state) != base_mutation_sig:
                        raise CheckpointRefusalError(
                            "workspace_mutated",
                            "Workspace state changed while this session import was staging; retry to avoid discarding intervening edits.",
                            remediation="Retry importing the session.",
                            status_code=409,
                            category="conflict",
                        )
                    if (
                        workspace_project_id(state, create=False) != init_pid
                        or workspace_project_epoch(state) != init_epoch
                    ):
                        raise CheckpointRefusalError(
                            "project_switched",
                            "Workspace project attachment changed while this session import was staging.",
                            remediation="Retry importing the session in the current project.",
                            status_code=409,
                            category="conflict",
                        )
                    if require_empty_v3 and not _workspace_is_empty_locked(state, dafc_state):
                        raise CheckpointRefusalError(
                            "workspace_not_empty",
                            "Automatic launch recovery aborted because work was already loaded into this workspace.",
                            remediation="Use manual recovery if you want to replace the current workspace.",
                            status_code=409,
                            category="conflict",
                        )
                v3_mrev: Optional[int] = None
                active_record: Optional[dict[str, Any]] = None
                if store is not None and staged_project is not None:
                    store.begin_project_publication()
                    publishing_guard_active = True
                    imported_info = store.publish_staged_project_bundle(
                        staged_project,
                        record_as_last=False,
                    )
                    published_project = True
                    # Durable disk finalization BEFORE live workspace mutation (R14-H05):
                    store.finalize_staged_project_bundle(staged_project, keep_hidden=True)
                    # Sample authoritative active checkpoint metadata + manifest revision together (R14-M02):
                    if saved_active_cp:
                        active_record, v3_mrev = store.get_record_with_manifest_rev(
                            saved_active_cp,
                            include_hidden=True,
                        )
                        if active_record is None:
                            for cand_e in ((staged_project.get("manifest") or {}).get("checkpoints") or []):
                                if isinstance(cand_e, dict) and cand_e.get("id") == saved_active_cp:
                                    active_record = copy.deepcopy(cand_e)
                                    active_record.pop("activation_pending", None)
                                    break
                    else:
                        v3_mrev = current_manifest_revision(store.project_id)
                else:
                    imported_info = None

                target_project_id = (
                    imported_info["project_id"]
                    if imported_info is not None
                    else empty_v3_project_id
                )
                extra_results = dict(restore_result.get("results") or {})
                if imported_info is not None:
                    extra_results["checkpoints_imported"] = imported_info["imported_count"]
                    extra_results["project_id"] = imported_info["project_id"]
                extra_hyd: dict[str, Any] = {}
                if project_meta.get("name"):
                    extra_hyd["session_import_name"] = str(project_meta["name"])
                resolved_active_id = (
                    active_record["id"]
                    if (imported_info is not None and isinstance(active_record, dict) and active_record.get("id"))
                    else None
                )
                hydration = _commit_candidate_into_workspace(
                    state,
                    candidate,
                    record=active_record,
                    payload=payload_shim,
                    restore_result={**restore_result, "results": extra_results},
                    verification=verification,
                    expected_base_generation=base_gen,
                    expected_mutation_sig=base_mutation_sig,
                    expected_project_id=init_pid,
                    expected_project_epoch=init_epoch,
                    check_project_id_strict=True,
                    verify_protection_tokens=v3_prot_specs,
                    require_empty_workspace=require_empty_v3,
                    dafc_state=dafc_state,
                    staged_contact_map=staged_cm,
                    project_id_override=target_project_id,
                    active_checkpoint_override=resolved_active_id,
                    defer_hydration_publish=bool(publishing_guard_active and store is not None),
                    extra_hydration_fields=extra_hyd or None,
                )
                if publishing_guard_active and store is not None:
                    from services.checkpoints import _rollback_deferred_commit
                    try:
                        store.commit_and_reveal_project(record_as_last=_is_main_workspace())
                    except BaseException:
                        # R16-H02: Durable project commit failed on disk; roll back live workspace
                        # BEFORE ending publication gate so NO observer ever saw gen+1!
                        _rollback_deferred_commit(state, hydration)
                        raise
                    committed = True
                    publishing_guard_active = False
                    _publish_deferred_hydration(
                        state,
                        hydration,
                        expected_manifest_rev=v3_mrev,
                        manifest_project_id=store.project_id,
                    )
                else:
                    committed = True
            finally:
                end_workspace_publication(state)
        hydration["results"] = extra_results
        if restore_result.get("reference_sequence_digest"):
            hydration["reference_sequence_digest"] = restore_result["reference_sequence_digest"]
        elif isinstance(extra_results, dict) and extra_results.get("reference_sequence_digest"):
            hydration["reference_sequence_digest"] = extra_results["reference_sequence_digest"]
        if restore_result.get("missing_packs"):
            hydration["missing_packs"] = restore_result["missing_packs"]
            hydration["pack_note"] = restore_result.get("pack_note")

        # Best-effort root index update AFTER durable commit (never fails or rolls back an already-committed import).
        if store is not None and imported_info is not None:
            try:
                record_project_in_index(
                    store.root_dir,
                    imported_info["project_id"],
                    record_as_last=_is_main_workspace(),
                    checkpoint_count=imported_info["imported_count"],
                )
            except Exception:
                pass
        return hydration
    except BaseException:
        if not committed:
            if candidate is not None:
                _dispose_candidate_state(candidate, state)
            _dispose_staged_contact_map(staged_cm)
            rollback_removed = True
            if published_project and store is not None:
                try:
                    _remove_staging_dir(store.project_dir)
                except Exception:
                    rollback_removed = False
                if os.path.exists(store.project_dir):
                    rollback_removed = False
                try:
                    remove_project_from_index(store.root_dir, store.project_id)
                except Exception:
                    pass
            elif store is not None and staged_project is not None:
                store.discard_staged_project_bundle(staged_project)
            # Only lift in-memory publishing guard if rollback actually removed the incomplete project dir;
            # otherwise retain hiding + durable .activating_project.json marker for deterministic recovery (R11-H03)!
            if publishing_guard_active and store is not None and rollback_removed:
                store.end_project_publication()
                publishing_guard_active = False
        raise
    finally:
        if v3_prot_store is not None and v3_claimed_tok is not None:
            v3_prot_store.release_protection_token(
                v3_claimed_tok,
                op_id=v3_op_id,
                expected_owner_ws_id=v3_owner_id,
            )


def _import_session(state, req, *, dafc_state=None) -> dict:
    raw = req.session
    is_v3 = isinstance(raw, dict) and raw.get("version") == "3.0" and isinstance(raw.get("active"), dict)
    active_session = raw["active"] if is_v3 else raw
    return restore_session_into_state(
        state,
        active_session,
        path_mapping=getattr(req, "path_mapping", None),
        dafc_state=dafc_state,
        bump_generation=True,
    )


def restore_session_into_state(
    state,
    session: dict,
    *,
    path_mapping: dict | None = None,
    dafc_state=None,
    bump_generation: bool = True,
    min_read_settings_revision: int = 0,
    is_staged_candidate: bool = False,
    strict_reference_identity: bool = False,
) -> dict:
    """Shared session-core reconstructor used by session import and staged checkpoint restore."""
    if not session:
        return {"success": False, "error": "Empty session data"}
    if is_staged_candidate:
        state._is_staged_candidate = True

    if path_mapping:
        from services.checkpoint_schema import CheckpointRefusalError
        from services.session_files import apply_typed_path_mapping

        try:
            session = apply_typed_path_mapping(session, path_mapping, strict_keys=True)
        except ValueError as exc:
            raise CheckpointRefusalError(
                "invalid_path_mapping",
                str(exc),
                remediation="Supply path_mapping entries only for declared file dependencies in the session.",
                status_code=400,
                category="validation",
            ) from exc

    # Restoring a session counts as using its drag-and-drop uploads, so the
    # upload cache keeps them past its retention window.
    from services.session_files import session_file_refs
    from services.upload_store import mark_uploads_used

    mark_uploads_used(ref["path"] for ref in session_file_refs(session))

    version = session.get("version", "1.0")
    if version not in ["1.0", "2.0", "2.1"]:
        return {"success": False, "error": f"Unsupported session version: {version}"}

    results = {
        "datasets_loaded": 0,
        "datasets_failed": [],
        "overlays_loaded": 0,
        "overlays_failed": [],
        "clustering_restored": False,
        "annotations_failed": [],
        "tracks_failed": [],
        "derived_layers_failed": [],
    }

    if not is_staged_candidate:
        # Consensus runs and their overlays belong to the datasets being replaced:
        # cancel them and detach the active result (a running job never installs).
        from services.consensus_workflow import dispose_session as dispose_consensus, session_run_ids
        # Runs the session carries (its saved classes refer to them) stay as they are; the rest go. None is deleted
        # before its replacement exists: they are restored under their own ids once the datasets are open.
        dispose_consensus(state, keep_fit_cache=True, keep_job_ids=session_run_ids(session))
        # Scans open in the workspace and live scans belong to it too (the feature hub reopens the session's own).
        from services.scan.jobs import dispose_session as dispose_scans
        dispose_scans(state)
        # Nucleosome jobs and active configurations belong to the replaced datasets too.
        from services.nuc.jobs import dispose_session as dispose_nuc
        dispose_nuc(state)
        # Plugin packs drop their work for the replaced session (keeping what the new one carries).
        run_hooks("session_import_begin", state, session)
    # Loads still running for the replaced datasets must not refill the caches.
    from services.dataset_generation import bump_dataset_generation
    for old_id in list(state.datasets):
        bump_dataset_generation(state, old_id)
    from services.file_handles import release_dataset_handles
    for dataset in state.datasets.values():
        release_dataset_handles(dataset)
    from services.read_pools import clear_all_pools
    clear_all_pools(state)
    from services.popout_tree import clear_popout_tree
    clear_popout_tree(state)
    state.datasets.clear()
    state.dataset_order.clear()
    state.modification_overlays.clear()
    state.orthogonal_tracks.clear() if isinstance(state.orthogonal_tracks, list) else None
    # Every cache keyed by dataset ID: the session may reuse an ID for another file.
    for cache_name in ("_broad_cache", "_meta_profile_cache", "_working_set_cache",
                       "_track_data_cache", "_track_region_cache",
                       "_methylation_cache", "_read_strand_calls"):
        cache = getattr(state, cache_name, None)
        if cache is not None:
            cache.clear()
    _replace_reference(state, session)
    # Catalog groups/tracks loaded before are gone with the datasets and tracks
    # (a group whose datasets the session brings back is kept, below).
    previous_catalog_members = {g: dict(m) for g, m in (getattr(state, "__dict__", {}).get("_catalog_members") or {}).items()}
    if hasattr(state, "_catalog_loaded"):
        state._catalog_loaded = {}
    if hasattr(state, "_catalog_loaded_tracks"):
        state._catalog_loaded_tracks = set()

    pack_datasets = []
    for dataset_data in (session.get("datasets") or []):
        try:
            restorer = restorer_for(dataset_data)
            if restorer is not None:
                # A built-in or plugin pack's dataset (alt_allele, live_lift, cluster pop-out): built once the
                # plain datasets and references are back (below). Checked before `paths` because read pools have
                # empty `paths` (their source paths live under `read_pool.source_paths`).
                pack_datasets.append((restorer, dataset_data))
                continue
            paths = dataset_data.get("paths", [])
            if not paths:
                continue
            if dataset_data.get("pack"):
                # Written by a plugin pack this build doesn't have: skipped (not a failure), and said so (missing_packs).
                results.setdefault("datasets_skipped", []).append({
                    "id": dataset_data.get("id", "unknown"),
                    "reason": "needs features this build doesn't include",
                    "pack": dataset_data.get("pack"),
                })
                continue

            path_arg = paths if len(paths) > 1 else paths[0]
            dataset_id = dataset_data.get("id", f"imported_{results['datasets_loaded']}")
            label = dataset_data.get("label")

            dataset = state.add_dataset(dataset_id, path_arg, label=label)
            if dataset_data.get("color"):
                dataset.color = dataset_data["color"]
            _restore_chemistry_override(dataset, dataset_data)
            # Derived layers attached from elsewhere (not found beside the
            # reads) come back from the bundles the session recorded.
            from services.dataset_registration import register_derived_layer_file
            from services.session_files import derived_bundle_paths

            for bundle in derived_bundle_paths(dataset_data):
                if any(bundle in ((meta or {}).get("bundle_paths") or [(meta or {}).get("bundle_path")])
                       for meta in (getattr(dataset, "derived_layers", None) or {}).values()):
                    continue  # already found beside the reads
                try:
                    if not register_derived_layer_file(dataset, bundle):
                        raise ValueError("no layers for this dataset in the bundle")
                except Exception as exc:
                    results["derived_layers_failed"].append({"id": dataset_id, "path": bundle, "error": str(exc)})

            # Explicitly restore & verify declared companion layers AND update available_layers
            # (both dict in production Dataset and list in mocks), enforcing exact inventory parity (R9-H11, R10-H12).
            if "companion_layers" in dataset_data and isinstance(dataset_data.get("companion_layers"), dict):
                declared_companions = dataset_data["companion_layers"]
                existing_comp = dict(getattr(dataset, "companion_layers", None) or {})
                restored_comp: dict = {}
                for ck, cv in declared_companions.items():
                    if isinstance(cv, list):
                        ok_paths = []
                        for cp in cv:
                            if isinstance(cp, str) and cp:
                                if not is_url(cp) and not os.path.isfile(cp):
                                    results.setdefault("companion_layers_failed", []).append({
                                        "id": dataset_id,
                                        "layer": ck,
                                        "path": cp,
                                        "error": "Companion layer file not found",
                                    })
                                else:
                                    ok_paths.append(cp)
                        if ok_paths:
                            restored_comp[ck] = ok_paths
                    elif isinstance(cv, str) and cv:
                        if not is_url(cv) and not os.path.isfile(cv):
                            results.setdefault("companion_layers_failed", []).append({
                                "id": dataset_id,
                                "layer": ck,
                                "path": cv,
                                "error": "Companion layer file not found",
                            })
                        else:
                            restored_comp[ck] = cv
                if is_staged_candidate:
                    # Detect unexpected rediscovered companions not in declared inventory (R10-H12).
                    unexpected = {}
                    for ek, ev in existing_comp.items():
                        if ek not in declared_companions:
                            unexpected[ek] = ev
                        else:
                            norm_e = [ev] if isinstance(ev, str) else list(ev or [])
                            norm_d = [declared_companions[ek]] if isinstance(declared_companions[ek], str) else list(declared_companions[ek] or [])
                            if [os.path.abspath(str(p)) for p in norm_e] != [os.path.abspath(str(p)) for p in norm_d]:
                                unexpected[ek] = ev
                    if unexpected:
                        results.setdefault("companion_layers_failed", []).append({
                            "id": dataset_id,
                            "error": f"Unexpected rediscovered companion layers differ from checkpoint declaration: {sorted(unexpected.keys())!r}",
                            "unexpected": unexpected,
                        })
                dataset.companion_layers = dict(restored_comp)
                avail = getattr(dataset, "available_layers", None)
                if isinstance(avail, dict):
                    for ek in existing_comp:
                        if ek not in restored_comp:
                            avail[ek] = False
                    for ck in restored_comp:
                        avail[ck] = True
                elif isinstance(avail, list):
                    for ck in restored_comp:
                        if ck not in avail:
                            avail.append(ck)

            results["datasets_loaded"] += 1

        except Exception as exc:
            results["datasets_failed"].append({
                "id": dataset_data.get("id", "unknown"),
                "error": str(exc),
            })

    if hasattr(state, "_catalog_loaded"):
        # Catalog membership names objects: a group stays loaded only if its members came back as datasets of
        # the same files under the same ids (an unrelated dataset under a reused id is not a member).
        from services.catalog_endpoint import rebuild_catalog_membership
        # Without recorded members there is no provenance, so nothing reads as loaded.
        rebuild_catalog_membership(state, previous_catalog_members)

    for overlay_data in (session.get("overlays") or []):
        try:
            overlay_id = overlay_data.get("id")
            overlay_path = overlay_data.get("path")
            if not overlay_path:
                continue

            if not is_url(overlay_path) and not os.path.exists(overlay_path):
                results["overlays_failed"].append({
                    "id": overlay_id,
                    "error": "File not found",
                })
                continue

            state.modification_overlays[overlay_id] = {
                "label": overlay_data.get("label", overlay_id),
                "path": overlay_path,
                "type": overlay_data.get("type", "unknown"),
                "color": overlay_data.get("color", "#9333ea"),
            }
            results["overlays_loaded"] += 1

        except Exception as exc:
            results["overlays_failed"].append({
                "id": overlay_data.get("id", "unknown"),
                "error": str(exc),
            })

    # Normalize legacy `tracks` alias into `orthogonal_tracks` inside reconstructor too (R11-H05).
    if isinstance(session.get("tracks"), list) and session["tracks"]:
        session = copy.deepcopy(session)
        merged_t = list(session.get("orthogonal_tracks") or [])
        merged_t.extend(session["tracks"])
        session["orthogonal_tracks"] = merged_t
        session.pop("tracks", None)

    for track_data in (session.get("orthogonal_tracks") or []):
        try:
            track_path = track_data.get("path", "")
            track_label = track_data.get("label", "")

            if track_path.startswith("motif://") and track_data.get("format") == "custom_motif":
                counts = track_data.get("counts")
                if counts and all(base in counts for base in "ACGT"):
                    from services import motifs as motif_service

                    pssm = motif_service.pwm_to_pssm(counts)
                    state.orthogonal_tracks.append({
                        "path": track_path,
                        "label": track_label,
                        "format": "custom_motif",
                        "render_mode": track_data.get("render_mode", "annotation"),
                        "category": track_data.get("category", "motif"),
                        "motif_name": track_data.get("motif_name", ""),
                        "motif_type": track_data.get("motif_type", ""),
                        "motif_source": track_data.get("motif_source"),
                        "counts": counts,
                        "pssm": pssm,
                        "threshold": track_data.get("threshold", 0.85),
                    })
            elif track_path:
                # Through the normal loader: BED files are parsed, remote URLs and
                # UCSC tracks are accepted, and a track that can't load is reported.
                from services.tracks_endpoint import add_track_for_request

                filters = track_data.get("filter_names")
                added = add_track_for_request(
                    state,
                    path=track_path,
                    label=track_label or None,
                    render_mode=track_data.get("render_mode"),
                    track_type=track_data.get("track_type"),
                    ucsc_genome=track_data.get("ucsc_genome"),
                    ucsc_track=track_data.get("ucsc_track"),
                    filter_names=",".join(filters) if isinstance(filters, list) else filters,
                    category=track_data.get("category"),
                )
                if not added.get("success"):
                    results["tracks_failed"].append({"path": track_path, "error": added.get("message", "could not load")})
        except Exception as exc:
            results["tracks_failed"].append({"path": track_data.get("path", ""), "error": str(exc)})

    from services.session_files import effective_standalone_gtf_path

    ref_info = session.get("reference", {}) or {}
    gtf_path = effective_standalone_gtf_path(session)
    if gtf_path:
        if os.path.isfile(gtf_path):
            try:
                state.gtf_data = load_gtf(gtf_path)
                state.gtf_path = gtf_path
            except Exception as exc:
                print(f"  Warning: session restore failed for GTF '{gtf_path}': {exc}")
                results["gtf_error"] = str(exc)
        else:
            results["gtf_error"] = f"GTF file not found: {gtf_path}"

    declarations = ref_info.get("genome_declarations")
    if declarations:
        from services.motifs import normalize_declarations
        # apply_typed_path_mapping() already relinked BOTH list and dict genome_declarations
        # exactly once (including swapped relinks), so pass None here to avoid double-mapping.
        state.genome_declarations = normalize_declarations(declarations, None)
        state.genome_declaration_rev = int(getattr(state, "genome_declaration_rev", 0) or 0) + 1
    ref_genome = ref_info.get("genome")
    ref_fasta = ref_info.get("fasta_path")
    if ref_genome:
        state.current_genome = ref_genome
    if ref_info.get("pairs"):
        expected_coll_digest = ref_info.get("sequence_digest")
        coll_identity_err = None
        actual_coll_digest = None
        if expected_coll_digest is not None or strict_reference_identity:
            from services.session_files import fasta_collection_sequence_digest
            actual_coll_digest = fasta_collection_sequence_digest(ref_info["pairs"])
            if expected_coll_digest is not None:
                if not isinstance(expected_coll_digest, str) or not actual_coll_digest or actual_coll_digest != expected_coll_digest:
                    coll_identity_err = (
                        "Reference collection FASTA files do not match the saved sequence digest; "
                        "refusing inaccurate reference reconstruction."
                    )
            elif strict_reference_identity:
                coll_identity_err = (
                    "Saved reference collection lacks a sequence digest required for strict exact crash recovery."
                )
        if coll_identity_err:
            results["fasta_error"] = coll_identity_err
        else:
            try:
                from services.reference_collection import load_reference_pairs
                if is_staged_candidate:
                    state._is_staged_candidate = True
                # load_reference_pairs stages all file/faidx/GTF I/O strictly off-lock and skips locking
                # on private staged candidates (R11-M01, R15-M05).
                load_reference_pairs(state, ref_info["pairs"])
                if actual_coll_digest is None:
                    from services.session_files import fasta_collection_sequence_digest
                    actual_coll_digest = fasta_collection_sequence_digest(ref_info["pairs"])
                if actual_coll_digest:
                    results["reference_sequence_digest"] = actual_coll_digest
            except Exception as exc:
                results["fasta_error"] = str(exc)
    elif ref_fasta:
        expected_seq_digest = ref_info.get("sequence_digest")
        seq_identity_err = None
        actual_seq_digest = None
        if expected_seq_digest is not None:
            from services.session_files import fasta_sequence_digest
            actual_seq_digest = fasta_sequence_digest(ref_fasta)
            if not isinstance(expected_seq_digest, str) or not actual_seq_digest or actual_seq_digest != expected_seq_digest:
                seq_identity_err = (
                    f"Reference FASTA {ref_fasta!r} does not match the saved sequence digest; "
                    "refusing inaccurate reference reconstruction."
                )
        elif strict_reference_identity:
            seq_identity_err = (
                f"Reference FASTA {ref_fasta!r} lacks a saved sequence digest required for strict exact crash recovery."
            )
        if seq_identity_err:
            results["fasta_error"] = seq_identity_err
        else:
            try:
                if is_staged_candidate:
                    err = state._load_fasta(ref_fasta)
                else:
                    from services.genome_loading import reference_lock
                    with reference_lock(state):
                        err = state._load_fasta(ref_fasta)
                if err:
                    print(f"  Session restore: FASTA load warning: {err}")
                    results["fasta_error"] = err
                else:
                    print(f"  Session restore: FASTA loaded: {ref_fasta}")
                    if actual_seq_digest is None:
                        from services.session_files import fasta_sequence_digest
                        actual_seq_digest = fasta_sequence_digest(getattr(state, "fasta_path", None) or ref_fasta)
                    if actual_seq_digest:
                        results["reference_sequence_digest"] = actual_seq_digest
            except Exception as exc:
                print(f"  Session restore: FASTA load failed: {exc}")
                results["fasta_error"] = str(exc)
    elif ref_genome == "plasmids" and (ref_info.get("plasmids") or []):
        # R19-H09: Supplemental plasmid-only workspace (no main FASTA or registry genome).
        # _restore_plasmids() below reconstructs every saved plasmid map and restores
        # state.current_genome = "plasmids".
        pass
    elif ref_genome:
        # R14-H10: Registry-only saved reference (e.g. IndexedDB recovery with currentGenome="dm6"
        # and fastaPath=null). Resolve and stage the verified local registry FASTA cache; refuse
        # activation via results["fasta_error"] if the saved reference sequence cannot be reconstructed!
        from services.genome_registry import GENOME_REGISTRY
        info = GENOME_REGISTRY.get(str(ref_genome))
        if not isinstance(info, dict):
            results["fasta_error"] = (
                f"Saved reference genome {ref_genome!r} is not in the genome registry and has no FASTA path."
            )
        else:
            from state.browser_state import cached_fasta_path, verified_cached_fasta
            local_genome_dir = os.path.join(os.path.expanduser("~"), ".fiberhmm", "genomes")
            fasta_urls = list(info.get("fasta_urls") or [])
            if info.get("fasta_url") and info["fasta_url"] not in fasta_urls:
                fasta_urls.insert(0, info["fasta_url"])
            verified = None
            if fasta_urls:
                try:
                    local_fasta = cached_fasta_path(local_genome_dir, fasta_urls)
                    if os.path.exists(local_fasta):
                        verified = verified_cached_fasta(fasta_urls)
                except Exception:
                    verified = None
            if verified:
                # R15-H07: Verify saved sequence identity (sequence_digest) or trusted source metadata!
                expected_seq_digest = ref_info.get("sequence_digest")
                seq_identity_err = None
                actual_seq_digest = None
                if expected_seq_digest is not None:
                    from services.session_files import fasta_sequence_digest
                    actual_seq_digest = fasta_sequence_digest(verified)
                    if not isinstance(expected_seq_digest, str) or not actual_seq_digest or actual_seq_digest != expected_seq_digest:
                        seq_identity_err = (
                            f"Cached FASTA for registry genome {ref_genome!r} does not match the saved sequence digest; "
                            "refusing inaccurate reference reconstruction."
                        )
                elif strict_reference_identity:
                    from state.browser_state import _read_fasta_source, _source_identity
                    rec_source = _read_fasta_source(verified)
                    allowed_sources = {_source_identity(u) for u in fasta_urls if u}
                    if not rec_source or rec_source not in allowed_sources:
                        seq_identity_err = (
                            f"Cached FASTA for registry genome {ref_genome!r} lacks verified source or sequence digest "
                            "identity required for exact crash recovery."
                        )
                if seq_identity_err:
                    results["fasta_error"] = seq_identity_err
                else:
                    try:
                        if is_staged_candidate:
                            err = state._load_fasta(verified)
                        else:
                            from services.genome_loading import reference_lock
                            with reference_lock(state):
                                err = state._load_fasta(verified)
                        if err:
                            results["fasta_error"] = err
                        else:
                            state.registry_fasta = (str(ref_genome), getattr(state, "fasta_path", None))
                            if actual_seq_digest is None:
                                from services.session_files import fasta_sequence_digest
                                actual_seq_digest = fasta_sequence_digest(verified)
                            if actual_seq_digest:
                                results["reference_sequence_digest"] = actual_seq_digest
                    except Exception as exc:
                        results["fasta_error"] = str(exc)
            else:
                results["fasta_error"] = (
                    f"Saved registry reference {ref_genome!r} has no verified local FASTA cache and cannot be reconstructed."
                )
    _restore_plasmids(state, ref_info.get("plasmids") or [], results)
    # R20-H08: Re-apply explicit main-reference circular and linear topology overrides AFTER
    # plasmids and datasets (which infer BAM/plasmid circularity) have been restored!
    circ_overrides = ref_info.get("circular_overrides") or []
    lin_overrides = ref_info.get("linear_overrides") or []
    if circ_overrides or lin_overrides:
        for ch_name in circ_overrides:
            try:
                size = state._chrom_size_for(ch_name) if hasattr(state, "_chrom_size_for") else None
                if not size:
                    raise ValueError(f"Chromosome not found for circular override: {ch_name!r}")
                state.set_circular_chrom(ch_name, source="user", size=size)
            except Exception as exc:
                results.setdefault("reference_topology_failed", []).append({"chrom": ch_name, "circular": True, "error": str(exc)})
        if lin_overrides:
            cur_circ = dict(getattr(state, "circular_chroms", None) or {})
            lin_set = set(getattr(state, "linear_chrom_overrides", None) or ())
            for ch_name in lin_overrides:
                translated = state.translate_chrom(ch_name) if hasattr(state, "translate_chrom") else ch_name
                cur_circ.pop(ch_name, None)
                cur_circ.pop(translated, None)
                lin_set.add(str(translated or ch_name))
            state.circular_chroms = cur_circ
            state.linear_chrom_overrides = lin_set
            if hasattr(state, "refresh_circular_chrom_flags"):
                state.refresh_circular_chrom_flags()
    declared_links = ref_info.get("plasmid_links") or []
    if results.get("plasmids_restored") or declared_links:
        # The datasets were restored before their maps: link them now, as saved, and verify exact
        # canonical map_path, dataset identity/paths, contig, and manual offsets (R10-M08, R11-M07).
        try:
            from services.plasmid_reconcile import _file_key, restore_session_links
            restored_links = restore_session_links(state, declared_links)
            results["plasmid_links_restored"] = len(restored_links)
            if declared_links:
                def _link_sig(item: dict) -> tuple:
                    mpath = _file_key(item.get("map_path")) if item.get("map_path") else ""
                    dpaths = tuple(_file_key(p) for p in (item.get("paths") or []) if p)
                    return (
                        mpath,
                        dpaths,
                        str(item.get("contig") or ""),
                        int(item.get("offset") or 0),
                    )
                if any(not isinstance(item, dict) for item in declared_links):
                    raise ValueError("All plasmid_links declarations must be objects.")
                expected_sigs = [_link_sig(item) for item in declared_links]
                actual_sigs = [_link_sig(item) for item in restored_links if isinstance(item, dict)]
                # Also verify exact count & dataset_id equality whenever explicitly declared (R12-H14).
                ds_id_mismatch = False
                if len(restored_links) == len(declared_links):
                    for decl_item, act_item in zip(declared_links, restored_links):
                        if (
                            isinstance(act_item, dict)
                            and decl_item.get("dataset_id")
                            and act_item.get("dataset_id") != decl_item.get("dataset_id")
                        ):
                            ds_id_mismatch = True
                            break
                if (
                    len(restored_links) != len(declared_links)
                    or len(actual_sigs) != len(expected_sigs)
                    or actual_sigs != expected_sigs
                    or ds_id_mismatch
                ):
                    results.setdefault("plasmid_links_failed", []).append({
                        "expected": expected_sigs,
                        "restored": actual_sigs,
                        "error": "Saved plasmid links could not be restored with exact map/dataset identity, ordering, and manual offsets.",
                    })
        except Exception as exc:
            results["plasmid_links_error"] = str(exc)

    # Each dataset's own reference (another assembly), after the datasets and
    # the main reference are back. A session without them clears any loaded.
    from services.panel_genomes import session_restore as _restore_panel_genomes
    restored_genomes = _restore_panel_genomes(state, session.get("panel_genomes"))
    if session.get("panel_genomes"):
        results["panel_genomes_restored"] = restored_genomes["restored"]
        if restored_genomes["failed"]:
            results["panel_genomes_failed"] = restored_genomes["failed"]
    # Plugin packs' datasets (built from their definition, or their built files reused) now that the sources and
    # every reference are back. They were not registered when the panel references were restored, so a saved
    # FASTA of theirs never stands in for the one built now.
    state.__dict__["_importing_read_pools"] = session.get("read_pools") or {}
    state.__dict__["_importing_read_pool_entries"] = [
        ds_data for _, ds_data in pack_datasets if isinstance(ds_data, dict) and ds_data.get("read_pool")
    ]
    try:
        for restorer, dataset_data in pack_datasets:
            try:
                opened = restorer.restore(state, dataset_data)
                restored_dataset = state.datasets.get(opened["dataset"]["id"])
                if restored_dataset is not None and dataset_data.get("color"):
                    restored_dataset.color = dataset_data["color"]
                if restored_dataset is not None:
                    _restore_chemistry_override(restored_dataset, dataset_data)
                results["datasets_loaded"] += 1
            except Exception as exc:
                results["datasets_failed"].append({"id": dataset_data.get("id", "unknown"), "error": str(exc)})
    finally:
        state.__dict__.pop("_importing_read_pools", None)
        state.__dict__.pop("_importing_read_pool_entries", None)
    # Re-attach any saved panel_genomes belonging to restored pop-out datasets (M8).
    if pack_datasets and session.get("panel_genomes"):
        from services import panel_genomes as _pg
        pg_section = session.get("panel_genomes")
        if isinstance(pg_section, dict):
            saved_assigns = pg_section.get("datasets") or pg_section.get("assignments") or {}
            if isinstance(saved_assigns, dict):
                with _pg._LOCK:
                    ctx = _pg.contexts(state)
                    assigns = _pg.assignments(state)
                    for _, ds_data in pack_datasets:
                        did = ds_data.get("id") if isinstance(ds_data, dict) else None
                        gkey = saved_assigns.get(did) if did else None
                        if did and did in state.datasets and gkey and gkey in ctx:
                            assigns[did] = gkey
    if pack_datasets:
        # Back in the session's dataset order.
        saved_order = [d.get("id") for d in session.get("datasets", []) if d.get("id") in state.datasets]
        rest = [d for d in state.dataset_order if d not in saved_order]
        state.dataset_order[:] = saved_order + rest
        for restorer in {id(r): r for r, _ in pack_datasets}.values():
            if restorer.finish is not None:
                restorer.finish(state)

    from services.popout_tree import restore_tree_from_session
    restore_tree_from_session(state, session, results)

    clustering = session.get("clustering", {})
    if clustering:
        from services.genome_loading import state_lock
        with state_lock(state):
            for dataset_id, cluster_data in clustering.items():
                if dataset_id in state.datasets and isinstance(cluster_data, dict):
                    ds = state.datasets[dataset_id]
                    fit = {str(k): int(v) for k, v in (cluster_data.get("assignments") or {}).items()}
                    ds.cluster_peak_regions = copy.deepcopy(cluster_data.get("peak_regions"))
                    ds.cluster_feature_settings = copy.deepcopy(cluster_data.get("feature_settings"))
                    prep_sampling = copy.deepcopy(cluster_data.get("preparation_sampling"))
                    ds.cluster_preparation_sampling = prep_sampling
                    ds.cluster_is_preview = bool(cluster_data.get("is_preview")) or (
                        isinstance(prep_sampling, dict) and prep_sampling.get("method") == "displayed_reads_v1"
                    )
                    ds.cluster_fit_sampled = bool(cluster_data.get("fit_sampled")) or bool(
                        isinstance(prep_sampling, dict)
                        and (
                            prep_sampling.get("method") == "displayed_reads_v1"
                            or int(prep_sampling.get("total_alignments") or 0) > int(prep_sampling.get("selected_names") or 0)
                        )
                    )
                    # (A session from before 3.1.4 has none: its datasets are one fit, as they were drawn.)
                    ds.cluster_fit_id = cluster_data.get("fit_id")
                    saved_rev = cluster_data.get("fit_revision")
                    ds.cluster_fit_revision = (
                        saved_rev if saved_rev is not None else int(getattr(ds, "cluster_fit_revision", 0) or 0) + 1
                    )
                    ds.cluster_element_info = _restore_cluster_element_info(cluster_data.get("element_info"))
                    ds.cluster_model = _restore_cluster_model(cluster_data.get("cluster_model"))

                    refill = cluster_data.get("refill")
                    if isinstance(refill, dict):
                        added_raw = refill.get("added_assignments") or {}
                        added = {str(k): int(v) for k, v in added_raw.items() if str(k) not in fit}
                        live = {**added, **fit}
                        ds.cluster_assignments = live
                        ds.cluster_refill_added = (ds.cluster_assignments, added)
                        raw_wids = refill.get("working_read_ids")
                        ds.cluster_refill_meta = {
                            "max_distance": refill.get("max_distance"),
                            "working_read_ids": list(raw_wids) if isinstance(raw_wids, list) else sorted(live.keys()),
                            "working_count": int(refill.get("working_count", len(raw_wids) if isinstance(raw_wids, list) else len(live))),
                            "chrom": refill.get("chrom"),
                            "start": refill.get("start"),
                            "end": refill.get("end"),
                            "label_space": refill.get("label_space") or ds.cluster_fit_id,
                        }
                        results["refill_restored"] = True
                    else:
                        ds.cluster_assignments = fit
                        ds.cluster_refill_added = None
                        ds.cluster_refill_meta = None
                    results["clustering_restored"] = True

    if isinstance(session.get("read_settings"), dict):
        from services.read_auxiliary_endpoint import restore_read_settings_snapshot
        restore_read_settings_snapshot(state, session["read_settings"], min_revision=min_read_settings_revision)
        results["read_settings_restored"] = True

    annotations = session.get("annotations", {})
    if hasattr(state, "annotation_state"):
        from models.domain import AnnotationFile, AnnotationState, AnnotationType

        state.annotation_state = AnnotationState()
        annotation_state = state.annotation_state
        annotation_state.enabled_types = dict(annotations.get("enabled_types", {}))
        annotation_state.confidence_thresholds = dict(annotations.get("confidence_thresholds", {}))
        annotation_state.type_colors = dict(annotations.get("type_colors", {}))
        for annotation_data in annotations.get("files", []):
            path = annotation_data.get("path")
            if not path or (not is_url(path) and not os.path.isfile(path)):
                results["annotations_failed"].append({
                    "id": annotation_data.get("id", "unknown"),
                    "error": "File not found",
                })
                continue
            annotation_file = AnnotationFile(
                annotation_data.get("id", "annotation"),
                path,
                annotation_data.get("label"),
            )
            annotation_file.active = bool(annotation_data.get("active", False))
            annotation_file.dataset_ids = list(annotation_data.get("dataset_ids", []))
            for type_data in annotation_data.get("annotation_types", []):
                annotation_type = AnnotationType(
                    name=type_data.get("name", "annotation"),
                    category=type_data.get("category", ""),
                    description=type_data.get("description", ""),
                    color=type_data.get("color"),
                )
                annotation_file.annotation_types[annotation_type.name] = annotation_type
            annotation_state.files[annotation_file.id] = annotation_file

    from services.consensus_workflow import restore_session_runs

    restored_runs, run_problems = restore_session_runs(state, session)
    results["consensus_runs_restored"] = len(restored_runs)
    results["consensus_runs_failed"] = run_problems
    from services.scan.session import restore_scans
    restored_scans, scan_problems = restore_scans(state, session)
    results["hub_scans_restored"] = len(restored_scans)
    results["hub_scans_failed"] = scan_problems
    # Plugin packs restore their parts; a session written with packs this build doesn't have is said so.
    if is_staged_candidate:
        run_hooks("session_import_end", state, session, results, strict=True)
    else:
        run_hooks("session_import_end", state, session, results)
    from services.hub.migration import legacy_runs
    hub_legacy = legacy_runs(state)
    results["hub_legacy"] = hub_legacy
    missing = _missing_packs(session)
    if missing:
        results["missing_packs"] = missing

    contact_map = session.get("contact_map")
    loaded_map = getattr(dafc_state, "cool_file", None) if dafc_state is not None else None
    if loaded_map and not _same_contact_map(contact_map, loaded_map):
        # The imported session has no contact map, or another one: the one
        # loaded before goes, or saving this session would bring it back (the
        # browser loads the session's own map after import; if that fails, or
        # nothing loads it, no map is better than the wrong one). Session
        # import and map loading are both local-only, so no other visitor
        # shares it.
        clear_contact_map(dafc_state)
    # Linked-session registries contain live, process-local IDs and may be
    # shared by several browser tabs/users. They are intentionally neither
    # imported nor replaced by portable session JSON.

    if bump_generation:
        from services.workspace_generation import (
            bump_workspace_generation,
            set_active_checkpoint_id,
        )
        new_gen = bump_workspace_generation(state)
        set_active_checkpoint_id(state, None)
        vp = session.get("viewport") if isinstance(session.get("viewport"), dict) else {}
        fe_dict = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
        state.live_figure_state = build_live_figure_state(vp, fe_dict, new_gen)
        apply_replacement_viewport(state, vp)
        bridge_cleanup = None
        try:
            from services.checkpoints import retire_obsolete_bridge_ops_locked
            events, stale_prepared = retire_obsolete_bridge_ops_locked(state, new_generation=new_gen)
            if events or stale_prepared:
                bridge_cleanup = (events, stale_prepared)
        except Exception:
            pass

    response_payload = {
        **state_import_payload(
            state,
            viewport=session.get("viewport", {}),
            frontend=session.get("frontend", {}),
            contact_map=contact_map,
        ),
        "results": results,
        "message": f"Loaded {results['datasets_loaded']} datasets, {results['overlays_loaded']} overlays",
        **({"effective_session": session} if is_staged_candidate else {}),
    }
    if bump_generation:
        try:
            from services.checkpoints import record_committed_hydration
            record_committed_hydration(state, response_payload)
        except Exception:
            pass
        if bridge_cleanup is not None:
            response_payload["_bridge_cleanup"] = bridge_cleanup
    return response_payload


def _chemistry_override(dataset) -> dict:
    """The dataset's chemistry when it was chosen in the browser, for the session.

    A chemistry declared in the file itself is read again from the file on import.
    """
    metadata = getattr(dataset, "chemistry_metadata", None) or {}
    from services.chemistry_metadata import dataset_consensus_chemistry

    chemistry = dataset_consensus_chemistry(dataset)
    if not chemistry or metadata.get("source") != "user-selection":
        return {}
    # Sanitize private read-pool scratch BAM paths from chemistry_metadata on export (H11).
    out_meta = metadata
    if getattr(dataset, "read_pool", None) and isinstance(metadata, dict):
        import copy
        from services.read_pools import is_read_pool_path
        out_meta = copy.deepcopy(metadata)
        if isinstance(out_meta.get("files"), list):
            src_paths = list(dataset.read_pool.get("source_paths") or [])
            lib_indices = list(dataset.read_pool.get("library_indices") or [])
            sanitized = []
            for idx, entry in enumerate(out_meta["files"]):
                if isinstance(entry, dict):
                    fcopy = dict(entry)
                    if is_read_pool_path(fcopy.get("path")):
                        src_idx = lib_indices[idx] if idx < len(lib_indices) else idx
                        if 0 <= src_idx < len(src_paths):
                            fcopy["path"] = _portable_path(src_paths[src_idx])
                        else:
                            fcopy.pop("path", None)
                    sanitized.append(fcopy)
                else:
                    sanitized.append(entry)
            out_meta["files"] = sanitized
    # family_scan_chemistry: the name before 3.0, for older Browsers opening this session.
    return {"consensus_chemistry": chemistry, "family_scan_chemistry": chemistry, "chemistry_metadata": out_meta}


def _missing_packs(session: dict) -> list[str]:
    """Labels of the plugin packs that wrote parts of this session and aren't in this build."""
    loaded = {info.name for info in loaded_packs()}
    written = session.get("packs") if isinstance(session.get("packs"), dict) else {}
    missing = {}
    for name, info in written.items():
        if name in loaded:
            continue
        # A pack that says which parts it wrote is missing only when the session holds one. A marker from before packs
        # listed their parts can't say: the browser, which knows each part the pack wrote and which this build has
        # (api/sessionPacks.ts), says what was left out; here only its datasets count (below).
        parts = info.get("parts") if isinstance(info, dict) else None
        if not isinstance(parts, list) or not any(session.get(k) for k in parts):
            continue
        missing[name] = (info or {}).get("label") or name if isinstance(info, dict) else name
    labels = {name: (info.get("label") if isinstance(info, dict) else None) or name for name, info in written.items()}
    for dataset_data in session.get("datasets", []) or []:
        name = dataset_data.get("pack") if isinstance(dataset_data, dict) else None
        # A dataset entry this build restores itself (a feature that left the pack for core) isn't missing.
        if name and name not in loaded and name not in missing and restorer_for(dataset_data) is None:
            missing[name] = labels.get(name, name)
    return sorted(set(missing.values()))


def _restore_chemistry_override(dataset, dataset_data: dict) -> None:
    """Put back a chemistry the session's user chose in the browser."""
    from services.chemistry_metadata import DECLARATIONS

    # Read-pool (pop-out) datasets already had their molecule_groups remapped to materialized BAMs by
    # restore_read_pool_dataset; never overwrite those runtime paths with portable source paths!
    if not getattr(dataset, "read_pool", None):
        dataset.molecule_groups = dataset_data.get("molecule_groups") or []
    dataset.joint_dedup = dataset_data.get("joint_dedup", "off")
    if dataset_data.get("lift_source_of"):
        dataset.lift_source_of = str(dataset_data["lift_source_of"])
    # consensus_chemistry; sessions saved before 3.0 call it family_scan_chemistry.
    chemistry = dataset_data.get("consensus_chemistry") or dataset_data.get("family_scan_chemistry")
    metadata = dataset_data.get("chemistry_metadata")
    if chemistry not in DECLARATIONS or not isinstance(metadata, dict):
        return
    if metadata.get("source") != "user-selection":
        return
    dataset.consensus_chemistry = chemistry
    if not hasattr(type(dataset), "family_scan_chemistry"):
        dataset.family_scan_chemistry = chemistry   # a plain object without the Dataset alias property
    dataset.chemistry_metadata = {**metadata, "chemistry": chemistry}


def _same_contact_map(contact_map, loaded_path) -> bool:
    """Whether the session's contact map is the file loaded now."""
    if not isinstance(contact_map, dict) or not contact_map.get("cool_file"):
        return False
    def norm(path):
        return os.path.realpath(os.path.expanduser(str(path)))
    return norm(contact_map["cool_file"]) == norm(loaded_path)


def clear_contact_map(dafc_state) -> None:
    """Unload the contact map: its handles, resolutions and expected caches
    (new objects, so a computation still running drops its result). The
    linked-session registry is kept."""
    if getattr(dafc_state, 'bb', None) is not None:
        try:
            dafc_state.bb.close()
        except Exception:
            pass
    dafc_state.clr = None
    dafc_state.cool_file = None
    dafc_state.bigbed_file = None
    dafc_state.bb = None
    dafc_state.resolutions = []
    dafc_state.current_resolution = 0
    dafc_state.chroms = []
    from services.byte_cache import shared_cache
    dafc_state.chrom_expected_cache = shared_cache('profiles')
    dafc_state.chrom_expected_computing = set()


def state_import_payload(state, *, viewport: dict, frontend: dict, contact_map=None) -> dict:
    """What the frontend's applyImportedState needs to show ``frontend`` on
    this server's loaded data. Shared by session import and figure rendering."""
    response_datasets = []
    for dataset_id in state.dataset_order:
        dataset = state.datasets[dataset_id]
        # Match dataset listing/registration, including live_lift and source
        # identity: restored controls and coverage caches need both immediately.
        # Older embedded callers still supply the lightweight dataset protocol.
        if hasattr(dataset, "to_dict"):
            response_datasets.append(dataset.to_dict())
            continue
        response_datasets.append({
            "id": dataset.id,
            "label": dataset.label,
            "path": dataset.paths[0] if dataset.paths else "",
            "paths": dataset.paths,
            "color": dataset.color,
            "data_type": dataset.data_type,
            "layer_type": dataset.layer_type,
            "available_layers": dataset.available_layers,
            "derived_layers": getattr(dataset, "derived_layers", {}),
            "consensus_chemistry": getattr(dataset, "consensus_chemistry", None) or getattr(dataset, "family_scan_chemistry", None),
            "family_scan_chemistry": getattr(dataset, "consensus_chemistry", None) or getattr(dataset, "family_scan_chemistry", None),
            "chemistry_metadata": getattr(dataset, "chemistry_metadata", None),
        })

    response_overlays = [
        {
            "id": overlay_id,
            "label": info["label"],
            "path": info["path"],
            "type": info["type"],
            "color": info["color"],
        }
        for overlay_id, info in getattr(state, "modification_overlays", {}).items()
    ]

    popout_tree_payload = None
    if getattr(state, "__dict__", {}).get("_popout_tree") is not None:
        try:
            from services.popout_tree import get_tree_payload
            popout_tree_payload = get_tree_payload(state)
        except Exception:
            popout_tree_payload = None

    from services.read_auxiliary_endpoint import capture_read_settings_snapshot
    from services.workspace_generation import workspace_generation

    return {
        "success": True,
        "viewport": viewport or {},
        "datasets": response_datasets,
        "overlays": response_overlays,
        "has_gtf": state.gtf_data is not None,
        "has_fasta": state.fasta is not None,
        "fasta_path": getattr(state, "fasta_path", None),
        "current_genome": getattr(state, "current_genome", None),
        "frontend": frontend or {},
        "contact_map": contact_map,
        **({"popout_tree": popout_tree_payload} if popout_tree_payload is not None else {}),
        "read_settings": capture_read_settings_snapshot(state),
        "workspace_generation": workspace_generation(state),
        "annotations": [
            annotation_file.to_dict()
            for annotation_file in getattr(getattr(state, "annotation_state", None), "files", {}).values()
        ],
    }
