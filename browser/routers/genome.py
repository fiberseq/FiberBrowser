"""Status, genome loading, sequence, and cache endpoints.

Extracted from server.py.
"""
from __future__ import annotations

import asyncio
from typing import Optional
import re
import os

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from state.dependencies import get_dafc_state, get_state
from services.genome_loading import load_genome_blocking
from services.circular_genome import MAX_USER_CIRCULAR_CHROM_SIZE, circular_chrom_size, circular_region_wraps, circular_view_segments
from services.plasmid_maps import PlasmidMap, parse_plasmid_map, plasmid_features_to_gtf_data
from services.supplemental_sequences import supplemental_sequence_for_chrom as _supplemental_sequence_for_chrom
from services.genome_registry import (
    GENOME_REGISTRY,
    get_default_initial_position,
    get_genome_cache_status,
    list_genomes,
)
from services.local_paths import normalize_local_path, path_access_error
from services.primer_config import primer_config_payload
from services.reference_contract import active_reference as _active_reference
from services.runtime import copilot_included, get_public_mode
from utils.chrom import normalize_chrom_name

router = APIRouter(tags=["genome"])


def _ensure_norm_chrom(transcripts):
    if transcripts is None or len(transcripts) == 0:
        return transcripts
    if "norm_chrom" not in transcripts.columns:
        transcripts = transcripts.copy()
        transcripts["norm_chrom"] = transcripts["chrom"].apply(normalize_chrom_name)
        return transcripts
    missing = transcripts["norm_chrom"].isna() if hasattr(transcripts["norm_chrom"], "isna") else []
    if getattr(missing, "any", lambda: False)():
        transcripts = transcripts.copy()
        transcripts.loc[missing, "norm_chrom"] = transcripts.loc[missing, "chrom"].apply(normalize_chrom_name)
    return transcripts


def _merge_gtf_data(existing, addition, contig: str | None = None):
    """Merge supplemental plasmid annotations into the active reference GTF.

    ``contig`` is the plasmid the addition annotates: its old rows are replaced
    even when the new map has no features at all.
    """
    if not addition and not contig:
        return existing
    addition = addition or {"transcripts": None, "exons": None}

    import pandas as pd

    existing = existing or {}
    # A plasmid's contig is annotated by its map alone: reloading a revised map
    # replaces that contig's rows (its feature IDs repeat, so appending would
    # mix the old features' exons into the new ones).
    added_tx = addition.get("transcripts") if isinstance(addition, dict) else None
    replaced = set()
    if added_tx is not None and len(added_tx) > 0 and "chrom" in pd.DataFrame(added_tx).columns:
        replaced = set(pd.DataFrame(added_tx)["chrom"].astype(str))
    if contig:
        replaced.add(str(contig))
    tx_parts = []
    exon_parts = []
    for payload in (existing, addition):
        transcripts = payload.get("transcripts") if isinstance(payload, dict) else None
        exons = payload.get("exons") if isinstance(payload, dict) else None
        if transcripts is not None:
            frame = pd.DataFrame(transcripts)
            if payload is existing and replaced and "chrom" in frame.columns:
                frame = frame[~frame["chrom"].astype(str).isin(replaced)]
            tx_parts.append(frame)
        if exons is not None:
            frame = pd.DataFrame(exons)
            if payload is existing and replaced and "chrom" in frame.columns:
                frame = frame[~frame["chrom"].astype(str).isin(replaced)]
            exon_parts.append(frame)

    transcripts = pd.concat(tx_parts, ignore_index=True) if tx_parts else pd.DataFrame()
    transcripts = _ensure_norm_chrom(transcripts)
    from services.gene_annotations import exon_table

    exons = exon_table(pd.concat(exon_parts, ignore_index=True) if exon_parts else None)

    tx_by_chrom = {}
    if len(transcripts) > 0 and "norm_chrom" in transcripts.columns:
        for norm_chrom, group in transcripts.groupby("norm_chrom"):
            tx_by_chrom[norm_chrom] = group

    merged = {**existing, **addition}
    merged["transcripts"] = transcripts
    merged["exons"] = exons
    merged["tx_by_chrom"] = tx_by_chrom
    return merged


def _append_gtf_path(existing_path: str | None, path: str) -> str:
    if not existing_path:
        return path
    paths = [part for part in str(existing_path).split(os.pathsep) if part]
    if path not in paths:
        paths.append(path)
    return os.pathsep.join(paths)


def _parse_map(path: str) -> PlasmidMap:
    """Parse a plasmid map; one on a connected cluster is fetched whole first (maps are small)."""
    from services.remote_sources import is_browsable_ref
    if is_browsable_ref(path):
        from services.remote_sources.opening import local_copy
        return parse_plasmid_map(local_copy(path))
    return parse_plasmid_map(path)


def _path_key(path: str) -> str:
    from services.remote_sources import is_browsable_ref
    return path if is_browsable_ref(path) else os.path.abspath(path)


def _load_plasmid_into_state(state, plasmid: PlasmidMap, path: str, *, record_library: bool = True) -> dict:
    """Publish a parsed plasmid map (sequence, metadata, features, genome id) under the state lock; the map is
    read and parsed by the caller, outside it. Performs ZERO filesystem I/O under lock (R18-M02, R20-M01)."""
    # Pre-resolve imports & sequence digest strictly BEFORE entering reference_write_lock (R18-M02).
    from services.genome_loading import reference_write_lock
    from services.library_hooks import note_plasmid_map_opened
    from services.plasmid_reconcile import sequence_md5
    import services.supplemental_sequences  # noqa: F401 - pre-import off-lock (R18-M02)
    from services.workspace_generation import (
        assert_workspace_not_publishing,
        bump_workspace_mutation_rev,
        bump_workspace_reference_rev,
        check_request_generation,
    )
    map_md5 = sequence_md5(plasmid.sequence)
    gtf_features = plasmid_features_to_gtf_data(plasmid)
    # Datasets and the reference it lands in: the workspace's state lock, then (a panel view) its context's.
    with reference_write_lock(state):
        check_request_generation(state, context="Load plasmid")
        assert_workspace_not_publishing(state, context="Load plasmid")
        res = _publish_plasmid(
            state,
            plasmid,
            path,
            map_md5=map_md5,
            gtf_features=gtf_features,
            record_library=False,
        )
    if record_library and path:
        note_plasmid_map_opened(path)
    return res


def _publish_plasmid(
    state,
    plasmid: PlasmidMap,
    path: str,
    *,
    map_md5: str | None = None,
    gtf_features: dict | None = None,
    record_library: bool = False,
) -> dict:
    from services.workspace_generation import bump_workspace_mutation_rev, bump_workspace_reference_rev
    label = os.path.basename(path) or plasmid.name
    add_kw = dict(
        source="plasmid_map",
        path=path,
        label=label,
        circular=plasmid.circular,
    )
    if getattr(type(state), "_supports_record_library_kwarg", False):
        add_kw["record_library"] = record_library
    state.add_supplemental_plasmid_reference(
        plasmid.name,
        plasmid.sequence,
        **add_kw,
    )
    if map_md5 is None:
        from services.plasmid_reconcile import sequence_md5
        map_md5 = sequence_md5(plasmid.sequence)
    metadata = dict(state.plasmid_metadata or {})
    # The map's own sequence (its origin): a BAM contig is matched against it.
    metadata[plasmid.name] = {**(metadata.get(plasmid.name) or {}), "map_md5": map_md5, "frame_offset": 0}
    state.plasmid_metadata = metadata
    state.gtf_data = _merge_gtf_data(
        state.gtf_data,
        gtf_features if gtf_features is not None else plasmid_features_to_gtf_data(plasmid),
        contig=plasmid.name,
    )
    state.gtf_path = _append_gtf_path(getattr(state, "gtf_path", None), path)
    if not getattr(state, "current_genome", None):
        state.current_genome = "plasmids"
    # R17-H08: Advance reference & mutation revisions on supplemental reference publication so in-flight
    # FASTA/genome loads detect the intervening acknowledged mutation and cannot overwrite it!
    bump_workspace_mutation_rev(state)
    bump_workspace_reference_rev(state)
    return {
        "success": True,
        "name": plasmid.name,
        "path": path,
        "length": len(plasmid.sequence),
        "circular": plasmid.circular,
        "feature_count": len(plasmid.features),
        "warnings": getattr(plasmid, "warnings", []),
        "current_genome": getattr(state, "current_genome", None),
    }


def _sequence_response_from_string(
    sequence: str,
    *,
    chrom: str,
    start: int,
    end: int,
    circular: bool,
) -> dict:
    chrom_len = len(sequence)
    if circular and circular_region_wraps(start, end, chrom_len):
        pieces = [
            sequence[segment.ref_start:segment.ref_end]
            for segment in circular_view_segments(start, end, chrom_len)
        ]
        return {
            "sequence": "".join(pieces).upper(),
            "chrom": chrom,
            "start": start,
            "end": end,
            "circular": True,
        }

    clamped_start = max(0, start)
    clamped_end = min(end, chrom_len)
    if clamped_start >= clamped_end:
        return {"sequence": "", "chrom": chrom, "start": clamped_start, "end": clamped_end, "circular": bool(circular)}
    return {
        "sequence": sequence[clamped_start:clamped_end].upper(),
        "chrom": chrom,
        "start": clamped_start,
        "end": clamped_end,
        "circular": bool(circular),
    }


@router.get("/api/status")
async def get_status(request: Request = None, state=Depends(get_state), dafc_state=Depends(get_dafc_state), initial_position: bool = True):
    """Get current data loading status.

    Offloads primer auto-selection and coherent workspace snapshotting to a worker thread so
    ``state_lock(state)`` is NEVER acquired on the asyncio event loop (R14-L01) and status fields
    always match the published workspace generation (R14-M08).
    """
    from services.checkpoint_schema import CheckpointRefusalError, check_lab_session_identity
    try:
        check_lab_session_identity(request)
    except CheckpointRefusalError as exc:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())

    from services.checkpoint_schema import CheckpointRefusalError
    from services.genome_check import blocking_mismatch, main_genome_dataset_ids
    from services.genome_loading import state_lock
    from services.reference_contract import active_reference_from_snapshot, snapshot_reference_fields_locked
    from services.server_activity import dataset_label_for, maybe_test_delay, track_activity
    from services.session_files import fasta_collection_sequence_digest, fasta_sequence_digest
    from services.workspace_generation import published_workspace_metadata, workspace_mutation_rev

    def _assemble_pre_pub_status(pub_meta: dict) -> dict:
        sf = pub_meta.get("status_fields") or {}
        return {
            "datasets": int(sf.get("datasets", 0)),
            "has_gtf": bool(sf.get("has_gtf", False)),
            "gene_count": int(sf.get("gene_count", 0)),
            "track_count": int(sf.get("track_count", 0)),
            "chroms": int(sf.get("chroms", 0)),
            "overlays": int(sf.get("overlays", 0)),
            "has_fasta": bool(sf.get("has_fasta", False)),
            "fasta_path": sf.get("fasta_path"),
            "fasta_error": sf.get("fasta_error"),
            "primers_enabled": True,
            "primer_config": pub_meta.get("primer_config") or {},
            "initial_position": None,
            "genome_mismatch": None,
            "config": sf.get("config") or {"prefetch_multiplier": 10},
            "cache": sf.get("cache") or {"broad": "0/50", "methylation": 0},
            "current_genome": sf.get("current_genome"),
            "reference": pub_meta.get("active_reference") or {"assembly": None, "fasta": None, "sequence": None},
            "reference_sequence_digest": pub_meta.get("reference_sequence_digest"),
            "startup_reference": bool(sf.get("startup_reference", False)),
            "circular_chroms": sf.get("circular_chroms") or {},
            "plasmids": sf.get("plasmids") or {},
            "has_fire": bool(sf.get("has_fire", False)),
            "public_mode": get_public_mode(),
            "workspace_generation": pub_meta["workspace_generation"],
            "features": {"copilot": copilot_included()},
        }

    def _build_status():
        # Retry briefly if workspace mutates between off-lock mismatch/primer calculation and coherent snapshot (R15-M06).
        for _attempt in range(3):
            with state_lock(state):
                pub_start = published_workspace_metadata(state)
                if pub_start.get("publishing") and "status_fields" in pub_start:
                    return _assemble_pre_pub_status(pub_start)
                start_gen = pub_start["workspace_generation"]
                start_mut = workspace_mutation_rev(state)
                has_datasets = bool(state.datasets)
                ds_ids = list(getattr(state, "dataset_order", None) or getattr(state, "datasets", {}).keys())

            if has_datasets or initial_position:
                first_label = dataset_label_for(state, ds_ids[0]) if ds_ids else None
                op_label = f"Opening {first_label}…" if first_label else "Checking datasets…"
                with track_activity("initial_position", op_label, state=state, datasets=ds_ids, phase="reading index") as handle:
                    maybe_test_delay(
                        "initial_position",
                        handle,
                        steps=4,
                        phases=("reading index", "checking genome", "sampling covered regions", "selecting initial view"),
                    )
                    genome_mismatch = blocking_mismatch(state) if has_datasets else None
                    main_ds = main_genome_dataset_ids(state) if has_datasets else None
                    if not initial_position or (genome_mismatch and not main_ds):
                        resolved_pos = None
                    else:
                        handle.update(phase="sampling covered regions")
                        resolved_pos = state.get_initial_position(10000, main_ds) or get_default_initial_position(
                            state.chroms if state.chroms else None,
                            getattr(dafc_state, "chroms", None),
                        )
            else:
                genome_mismatch = None
                resolved_pos = None

            # Resolve primer config (which may auto-select a BLAST DB under state_lock) on this worker thread (R14-L01).
            primer_cfg = primer_config_payload(state)

            # Pure in-memory coherent snapshot under state_lock (ZERO os.stat / os.path.realpath under lock, R15-M05).
            with state_lock(state):
                pub_end = published_workspace_metadata(state)
                if pub_end.get("publishing") and "status_fields" in pub_end:
                    return _assemble_pre_pub_status(pub_end)
                if pub_end["workspace_generation"] != start_gen or workspace_mutation_rev(state) != start_mut:
                    continue
                ref_snap = snapshot_reference_fields_locked(state)
                ref_pairs = list(getattr(state, "reference_pairs", None) or ())
                gene_count = 0
                if state.gtf_data is not None and 'transcripts' in state.gtf_data:
                    gene_count = int(len(state.gtf_data['transcripts']))
                methylation_cache_entries = len(getattr(state, '_methylation_cache', {}))
                broad_cache_entries = len(getattr(state, '_broad_cache', {}))
                broad_cache_max = getattr(state, '_broad_cache_max', 50)
                payload = {
                    "datasets": len(state.datasets),
                    "has_gtf": state.gtf_data is not None and len(state.gtf_data) > 0,
                    "gene_count": gene_count,
                    "track_count": len(state.orthogonal_tracks),
                    "chroms": len(state.chroms),
                    "overlays": len(getattr(state, 'modification_overlays', {})),
                    "has_fasta": state.fasta is not None or bool(getattr(state, "plasmid_sequences", {})),
                    "fasta_path": state.fasta_path,
                    "fasta_error": getattr(state, 'fasta_error', None),
                    "primers_enabled": True,
                    "primer_config": primer_cfg,
                    "initial_position": resolved_pos,
                    "genome_mismatch": genome_mismatch,
                    "config": dict(getattr(state, 'config', {'prefetch_multiplier': 10}) or {'prefetch_multiplier': 10}),
                    "cache": {
                        "broad": f"{broad_cache_entries}/{broad_cache_max}",
                        "methylation": methylation_cache_entries,
                    },
                    "current_genome": getattr(state, 'current_genome', None),
                    "startup_reference": bool(getattr(state, "startup_fasta", None)) and state.fasta_path == getattr(state, "startup_fasta", None),
                    "circular_chroms": dict(getattr(state, "circular_chroms", {})),
                    "plasmids": dict(getattr(state, "plasmid_metadata", {})),
                    "has_fire": state.fire_df is not None,
                    "public_mode": get_public_mode(),
                    "workspace_generation": pub_end["workspace_generation"],
                    "features": {"copilot": copilot_included()},
                }
            # Compute reference identity and sequence digest strictly OFF state_lock (R15-M05, R15-H07, R16-H07).
            payload["reference"] = active_reference_from_snapshot(*ref_snap)
            if ref_pairs:
                payload["reference_sequence_digest"] = fasta_collection_sequence_digest(ref_pairs)
            else:
                payload["reference_sequence_digest"] = fasta_sequence_digest(ref_snap[1]) if ref_snap[1] else None
            # Final O(1) coherence revalidation after off-lock digest calculation so status NEVER pairs
            # a superseded reference/digest with a changed workspace generation or mutation rev (R16-M03).
            with state_lock(state):
                pub_final = published_workspace_metadata(state)
                if pub_final.get("publishing") and "status_fields" in pub_final:
                    return _assemble_pre_pub_status(pub_final)
                if pub_final["workspace_generation"] != start_gen or workspace_mutation_rev(state) != start_mut:
                    continue
            return payload

        raise CheckpointRefusalError(
            "publication_in_progress",
            "Workspace changed continuously while computing status; retry shortly.",
            status_code=409,
            category="conflict",
        )

    try:
        return await asyncio.to_thread(_build_status)
    except CheckpointRefusalError as exc:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.get("/api/sequence")
async def get_sequence(chrom: str, start: int, end: int, request: Request = None,
    state=Depends(get_state)):
    """Get reference sequence for a genomic region. A page naming its reference (X-FiberBrowser-Reference) is
    refused when it is not the active one (409): bases are never read for another assembly's coordinates.

    Offloads reference validation and native FASTA fetching to a worker thread so slow filesystems or cold
    handles never block the asyncio event loop (R15-M10), and guards against mid-fetch workspace replacement.
    """
    from fastapi.responses import JSONResponse
    from services.genome_loading import state_lock
    from services.reference_contract import (
        HEADER as _REF_HEADER,
        active_reference_from_snapshot,
        require_active_reference_from_snapshot,
        snapshot_reference_fields_locked,
    )
    from services.workspace_generation import WorkspaceReplacedError, workspace_generation

    requested_start = int(start)
    requested_end = int(end)
    # Safety cap: max 10kb per request
    if requested_end - requested_start > 10000:
        requested_end = requested_start + 10000
    is_panel = request is not None and "panel_genome" in request.query_params
    has_ref_header = bool(request is not None and request.headers.get(_REF_HEADER))

    def _fetch_sequence():
        with state_lock(state):
            init_gen = workspace_generation(state)
            ref_snap = snapshot_reference_fields_locked(state)
            chrom_map = dict(getattr(state, "chrom_map", None) or {}) or None
            supplemental = _supplemental_sequence_for_chrom(state, chrom)
            if supplemental is not None:
                supp_circ = bool(circular_chrom_size(state, supplemental[0]))
            else:
                supp_circ = False
            circ_size = circular_chrom_size(state, chrom)

        if not is_panel:
            require_active_reference_from_snapshot(request, *ref_snap)

        fasta_obj = ref_snap[2]

        def _check_not_replaced(*, expected_supplemental=None) -> None:
            with state_lock(state):
                cur_gen = workspace_generation(state)
                cur_snap = snapshot_reference_fields_locked(state)
                if expected_supplemental is not None:
                    cur_supp = _supplemental_sequence_for_chrom(state, chrom)
                    changed = (cur_gen != init_gen) or (cur_supp != expected_supplemental)
                else:
                    cur_fasta = getattr(state, "fasta", None)
                    changed = (cur_gen != init_gen) or (cur_fasta is not fasta_obj)
            if changed:
                if has_ref_header and not is_panel:
                    active = active_reference_from_snapshot(*cur_snap)
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "reference_mismatch",
                            "message": "Refused: workspace reference changed while fetching sequence.",
                            "reference": active,
                        },
                    )
                raise WorkspaceReplacedError(
                    init_gen,
                    cur_gen,
                    "Workspace reference changed while fetching sequence.",
                )

        if supplemental is not None:
            ref_name, sequence = supplemental
            out = _sequence_response_from_string(
                sequence,
                chrom=ref_name,
                start=requested_start,
                end=requested_end,
                circular=supp_circ,
            )
            _check_not_replaced(expected_supplemental=supplemental)
            return out

        if fasta_obj is None:
            raise HTTPException(status_code=404, detail="No FASTA loaded")

        # The FASTA's own name for chrom (chr prefix, chrM/MT, roman numerals).
        from utils.chrom import resolve_reference_name

        try:
            ref_name = resolve_reference_name(chrom, fasta_obj.references, chrom_map)
            if ref_name is None:
                _check_not_replaced()
                raise HTTPException(status_code=404, detail=f"Chromosome {chrom} not found in FASTA")

            chrom_len = fasta_obj.get_reference_length(ref_name)
            if circ_size and circular_region_wraps(requested_start, requested_end, chrom_len):
                pieces = [
                    fasta_obj.fetch(ref_name, segment.ref_start, segment.ref_end).upper()
                    for segment in circular_view_segments(requested_start, requested_end, chrom_len)
                ]
                out = {
                    "sequence": "".join(pieces),
                    "chrom": chrom,
                    "start": requested_start,
                    "end": requested_end,
                    "circular": True,
                }
            else:
                # Clamp to valid range for ordinary linear requests.
                s = max(0, requested_start)
                e = min(requested_end, chrom_len)
                if s >= e:
                    out = {"sequence": "", "chrom": chrom, "start": s, "end": e}
                else:
                    seq = fasta_obj.fetch(ref_name, s, e).upper()
                    out = {"sequence": seq, "chrom": chrom, "start": s, "end": e, "circular": False}
        except HTTPException:
            raise
        except WorkspaceReplacedError:
            raise
        except Exception:
            _check_not_replaced()
            raise

        _check_not_replaced()
        return out

    try:
        return await asyncio.to_thread(_fetch_sequence)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())


@router.post("/api/load_fasta")
async def load_fasta_endpoint(
    path: str,
    request: Request = None,
    state=Depends(get_state),
):
    """Load a FASTA file at runtime.

    Stages FASTA opening strictly outside ``state_lock``, claims any initiating safety
    protection token for the full load lifetime, and revalidates workspace generation,
    project epoch, and mutation signature before installing (R13-H10, R13-M09).
    """
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import WorkspaceReplacedError

    original_path = path
    path = normalize_local_path(path)
    raw_pid = request.headers.get("X-FiberBrowser-Project-Id") if request is not None else None
    raw_prot = request.headers.get("X-FiberBrowser-Protection-Token") if request is not None else None

    def load():
        import secrets as _secrets
        from services.checkpoint_store import CheckpointStore, valid_project_id
        from services.checkpoints import (
            _claim_protection_tokens_for_op,
            _live_mutation_signature_locked,
            _release_protection_tokens,
            release_protection_token_for_request,
        )
        from services.genome_loading import _close_handle_off_lock, reference_lock, reference_write_lock, state_lock
        from services.server_activity import track_activity
        from services.workspace_generation import (
            assert_workspace_not_publishing,
            bump_workspace_mutation_rev,
            bump_workspace_reference_rev,
            check_request_generation,
            workspace_generation,
            workspace_project_epoch,
            workspace_project_id,
            workspace_reference_rev,
        )
        from state.browser_state import BrowserState

        op_id = f"load-fasta:{_secrets.token_urlsafe(8)}"
        claimed_tokens: list = []
        staged = None
        retired_fasta = None
        init_gen: Optional[int] = None
        init_epoch: Optional[int] = None
        init_ref_rev: Optional[int] = None

        def set_error(message):
            # R14-H07 / R16-H09: NEVER write a delayed validation/load error into a replacement/superseded workspace!
            with reference_write_lock(state):
                check_request_generation(state, context="Load FASTA")
                assert_workspace_not_publishing(state, context="Load FASTA")
                if init_gen is not None and workspace_generation(state) != init_gen:
                    raise WorkspaceReplacedError(init_gen, workspace_generation(state), "Workspace was replaced while loading FASTA.")
                if init_epoch is not None and workspace_project_epoch(state) != init_epoch:
                    raise CheckpointRefusalError(
                        "project_switched",
                        "Workspace project changed while loading FASTA.",
                        status_code=409,
                        category="conflict",
                    )
                if init_ref_rev is not None and workspace_reference_rev(state) != init_ref_rev:
                    raise CheckpointRefusalError(
                        "reference_changed",
                        "Active reference changed while loading FASTA.",
                        status_code=409,
                        category="conflict",
                    )
                state.fasta_error = message
            return {"success": False, "error": message}

        fasta_name = os.path.basename(path) if "://" not in str(path) else "FASTA"
        try:
            with track_activity("genome_load", f"Loading reference {fasta_name}…", state=state, phase="opening FASTA"):
                with state_lock(state):
                    check_request_generation(state, context="Load FASTA")
                    assert_workspace_not_publishing(state, context="Load FASTA")
                    live_pid = workspace_project_id(state, create=False)
                    if raw_pid and live_pid is not None and str(live_pid) != str(raw_pid).strip():
                        raise CheckpointRefusalError(
                            "project_switched",
                            "Workspace project changed before loading reference FASTA.",
                            status_code=409,
                            category="conflict",
                        )
                    init_gen = workspace_generation(state)
                    init_epoch = workspace_project_epoch(state)
                    init_ref_rev = workspace_reference_rev(state)
                    init_sig = _live_mutation_signature_locked(state)

                if raw_prot:
                    prot_pid = str(raw_pid).strip() if raw_pid else (str(live_pid) if live_pid else None)
                    if prot_pid and valid_project_id(prot_pid):
                        pstore = CheckpointStore(prot_pid)
                        claimed_tokens = _claim_protection_tokens_for_op(
                            state,
                            op_id,
                            pstore,
                            None,
                            owner_epoch=init_epoch,
                            owner_generation=init_gen,
                            expected_mutation_sig=init_sig,
                            explicit_token=raw_prot,
                            ttl_seconds=None,
                        )

                if not path.startswith(("http://", "https://")):
                    access_error = path_access_error(path, original_path=original_path, expected="file")
                    if access_error:
                        return set_error(access_error)

                use_staged = (
                    isinstance(state, BrowserState)
                    and hasattr(state, "stage_fasta_off_lock")
                    and "_load_fasta" not in getattr(state, "__dict__", {})
                    and type(state)._load_fasta is BrowserState._load_fasta
                )
                if use_staged:
                    staged, err = state.stage_fasta_off_lock(path)
                    with reference_write_lock(state):
                        check_request_generation(state, context="Load FASTA")
                        assert_workspace_not_publishing(state, context="Load FASTA")
                        if workspace_generation(state) != init_gen:
                            raise WorkspaceReplacedError(init_gen, workspace_generation(state), "Workspace was replaced while loading FASTA.")
                        if workspace_project_epoch(state) != init_epoch:
                            raise CheckpointRefusalError(
                                "project_switched",
                                "Workspace project changed while loading FASTA.",
                                status_code=409,
                                category="conflict",
                            )
                        if workspace_reference_rev(state) != init_ref_rev:
                            raise CheckpointRefusalError(
                                "reference_changed",
                                "Active reference changed while loading FASTA.",
                                status_code=409,
                                category="conflict",
                            )
                        if raw_prot and _live_mutation_signature_locked(state) != init_sig:
                            raise CheckpointRefusalError(
                                "workspace_mutated",
                                "Workspace changed after safety checkpoint was created; refusing stale FASTA load.",
                                status_code=409,
                                category="conflict",
                            )
                        if err is None and staged is not None:
                            retired_fasta = state.install_staged_fasta_locked(staged)
                            staged = None
                            resp = {
                                "success": True,
                                "path": state.fasta_path,
                                "sequences": state.fasta.nreferences,
                                "inferred_genome": state.current_genome,
                            }
                        else:
                            state.fasta_error = err or "Failed to load FASTA"
                            return {"success": False, "error": state.fasta_error}
                    _close_handle_off_lock(state, retired_fasta)
                    retired_fasta = None
                    from services.session_files import fasta_sequence_digest
                    if resp.get("path"):
                        resp["reference_sequence_digest"] = fasta_sequence_digest(resp["path"])
                    from services.recent_genomes import record
                    record(state)
                    return resp

                with reference_write_lock(state):
                    check_request_generation(state, context="Load FASTA")
                    assert_workspace_not_publishing(state, context="Load FASTA")
                    if workspace_generation(state) != init_gen:
                        raise WorkspaceReplacedError(init_gen, workspace_generation(state), "Workspace was replaced while loading FASTA.")
                    if workspace_project_epoch(state) != init_epoch:
                        raise CheckpointRefusalError(
                            "project_switched",
                            "Workspace project changed while loading FASTA.",
                            status_code=409,
                            category="conflict",
                        )
                    if workspace_reference_rev(state) != init_ref_rev:
                        raise CheckpointRefusalError(
                            "reference_changed",
                            "Active reference changed while loading FASTA.",
                            status_code=409,
                            category="conflict",
                        )
                    if raw_prot and _live_mutation_signature_locked(state) != init_sig:
                        raise CheckpointRefusalError(
                            "workspace_mutated",
                            "Workspace changed after safety checkpoint was created; refusing stale FASTA load.",
                            status_code=409,
                            category="conflict",
                        )
                    err = state._load_fasta(path)
                    if err is None and state.fasta is not None:
                        state.reference_pairs = None
                        state.fasta_error = None
                        bump_workspace_mutation_rev(state)
                        bump_workspace_reference_rev(state)
                        resp = {
                            "success": True,
                            "path": state.fasta_path,
                            "sequences": state.fasta.nreferences,
                            "inferred_genome": state.current_genome,
                        }
                    else:
                        state.fasta_error = err or "Failed to load FASTA"
                        return {"success": False, "error": state.fasta_error}
                from services.session_files import fasta_sequence_digest
                if resp.get("path"):
                    resp["reference_sequence_digest"] = fasta_sequence_digest(resp["path"])
                from services.recent_genomes import record
                record(state)
                return resp
        except (WorkspaceReplacedError, CheckpointRefusalError):
            if staged is not None:
                BrowserState.dispose_staged_fasta(staged)
                staged = None
            raise
        except Exception as e:
            if staged is not None:
                BrowserState.dispose_staged_fasta(staged)
                staged = None
            return set_error(str(e))
        finally:
            if staged is not None:
                BrowserState.dispose_staged_fasta(staged)
            if retired_fasta is not None:
                _close_handle_off_lock(state, retired_fasta)
            if claimed_tokens:
                _release_protection_tokens(state, claimed_tokens, op_id=op_id)

    try:
        return await asyncio.to_thread(load)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.post("/api/load_plasmid")
async def load_plasmid_endpoint(path: str, state=Depends(get_state)):
    """Load a native plasmid map as a supplemental chromosome/reference."""
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import WorkspaceReplacedError

    original_path = path
    path = normalize_local_path(path)
    try:
        access_error = path_access_error(path, original_path=original_path, expected="file")
        if access_error:
            return {"success": False, "error": access_error}
        plasmid = await asyncio.to_thread(_parse_map, path)
        result = await asyncio.to_thread(_load_plasmid_into_state, state, plasmid, path)
        return {**result, **(await asyncio.to_thread(_reconcile_loaded_maps, state, [plasmid.name]))}
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())
    except Exception as exc:
        return {"success": False, "error": str(exc)}


def _reconcile_loaded_maps(state, names) -> dict:
    """Link the datasets already loaded whose contigs are these maps' sequences."""
    from services.plasmid_reconcile import reconcile
    try:
        report = reconcile(state, chroms=names)
    except Exception as exc:
        return {"links": [], "problems": [{"kind": "error", "message": f"Plasmid check failed: {exc}", "can_confirm": False}]}
    return {"links": report["links"], "problems": report["problems"]}


@router.post("/api/load_plasmids")
async def load_plasmids_endpoint(paths: list[str] = Body(..., embed=True), state=Depends(get_state)):
    """Load multiple native plasmid maps as supplemental chromosomes."""
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import WorkspaceReplacedError
    loaded = []
    errors = []
    for raw_path in paths or []:
        original_path = raw_path
        path = normalize_local_path(raw_path)
        try:
            access_error = path_access_error(path, original_path=original_path, expected="file")
            if access_error:
                errors.append({"path": original_path, "error": access_error})
                continue
            plasmid = await asyncio.to_thread(_parse_map, path)
            loaded.append(await asyncio.to_thread(_load_plasmid_into_state, state, plasmid, path))
        except (WorkspaceReplacedError, CheckpointRefusalError) as exc:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=getattr(exc, "status_code", 409), content=exc.to_response_body())
        except Exception as exc:
            errors.append({"path": original_path, "error": str(exc)})

    report = await asyncio.to_thread(_reconcile_loaded_maps, state, [item["name"] for item in loaded]) if loaded else {}
    return {
        "success": len(loaded) > 0 and not errors,
        "loaded": loaded,
        "errors": errors,
        "count": len(loaded),
        **report,
    }


def _loaded_map_chrom(state, path: str) -> str | None:
    for name, meta in (getattr(state, "plasmid_metadata", None) or {}).items():
        if (meta or {}).get("source") == "plasmid_map" and not meta.get("map_chrom") and meta.get("path") \
                and _path_key(meta["path"]) == _path_key(path):
            return name
    return None


def _dataset_with_paths(state, paths: list[str]) -> str | None:
    from services.remote_sources import is_source_ref
    wanted = [_path_key(p) for p in paths]
    for dataset_id in getattr(state, "dataset_order", None) or []:
        dataset = state.datasets.get(dataset_id)
        if dataset is None:
            continue
        own = dataset.paths or [dataset.path]
        if getattr(dataset, "is_remote", False) and not all(is_source_ref(p) for p in own):
            continue
        if [_path_key(p) for p in own] == wanted:
            return dataset_id
    return None


def _open_plasmid_dataset(state, map_path: str, bam_paths: list[str], reference_fasta: str | None) -> dict:
    from models.requests import AddDatasetRequest
    from services.dataset_endpoint import add_dataset_for_request
    from services.plasmid_reconcile import links_payload, reconcile

    map_chrom = _loaded_map_chrom(state, map_path)
    plasmid_result = None
    if map_chrom is None:
        plasmid = _parse_map(map_path)
        plasmid_result = _load_plasmid_into_state(state, plasmid, map_path)
        map_chrom = plasmid.name
    dataset_ids, datasets, errors = [], [], []
    for bam_path in bam_paths:
        existing = _dataset_with_paths(state, [bam_path])
        if existing is None:
            added = add_dataset_for_request(state, AddDatasetRequest(path=bam_path))
            if not added.get("success"):
                errors.append({"path": bam_path, "error": added.get("error") or "could not load"})
                continue
            existing = added["dataset"]["id"]
        dataset_ids.append(existing)
    report = reconcile(state, chroms=[map_chrom], dataset_ids=dataset_ids,
                       reference_fasta=reference_fasta, report_unmatched=True)
    for dataset_id in dataset_ids:
        datasets.append(state.datasets[dataset_id].to_dict())
    meta = state.plasmid_metadata.get(map_chrom) or {}
    links = [link for link in links_payload(state)["links"] if link.get("dataset_id") in dataset_ids
             and link.get("map_chrom") == map_chrom]
    return {
        "success": bool(dataset_ids) or not bam_paths,
        "plasmid": plasmid_result or {
            "success": True, "name": map_chrom, "path": map_path, "length": meta.get("size"),
            "circular": meta.get("circular", True), "already_loaded": True,
        },
        # Where to look: the chromosome the first linked dataset's reads are on.
        "chrom": links[0]["chrom"] if links else map_chrom,
        "datasets": datasets,
        "links": links,
        "problems": report["problems"],
        "errors": errors,
        "current_genome": getattr(state, "current_genome", None),
    }


@router.post("/api/plasmid/open")
async def open_plasmid_dataset_endpoint(
    map_path: str = Body(..., embed=True),
    bam_paths: list[str] = Body(default_factory=list, embed=True),
    reference_fasta: str | None = Body(None, embed=True),
    state=Depends(get_state),
):
    """Open a plasmid map with the BAM(s) aligned to it: the map is loaded, the
    BAMs are added, and each BAM contig that is the map's sequence (renamed or
    rotated) is linked to it. ``problems`` says what differs for the rest."""
    original = map_path
    map_path = normalize_local_path(map_path)
    access_error = path_access_error(map_path, original_path=original, expected="file")
    if access_error:
        return {"success": False, "error": access_error}
    if reference_fasta:
        original_fasta = reference_fasta
        reference_fasta = normalize_local_path(reference_fasta)
        fasta_error = path_access_error(reference_fasta, original_path=original_fasta, expected="file")
        if fasta_error:
            return {"success": False, "error": fasta_error}
    paths = []
    for raw in bam_paths or []:
        path = normalize_local_path(raw)
        error = path_access_error(path, original_path=raw, expected="file")
        if error:
            return {"success": False, "error": error}
        paths.append(path)
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import WorkspaceReplacedError
    try:
        return await asyncio.to_thread(_open_plasmid_dataset, state, map_path, paths, reference_fasta)
    except (WorkspaceReplacedError, CheckpointRefusalError) as exc:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=getattr(exc, "status_code", 409), content=exc.to_response_body())
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/plasmid/confirm")
async def confirm_plasmid_link_endpoint(
    chrom: str = Body(..., embed=True),
    dataset_id: str = Body(..., embed=True),
    contig: str = Body(..., embed=True),
    offset: int = Body(0, embed=True),
    state=Depends(get_state),
):
    """Link a BAM contig to a map when its sequence could not be checked (the user says it is that plasmid)."""
    # In a worker: the link is published under the state lock (services/genome_loading).
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import WorkspaceReplacedError
    try:
        return await asyncio.to_thread(_confirm_plasmid_link, state, chrom, dataset_id, contig, offset)
    except (WorkspaceReplacedError, CheckpointRefusalError) as exc:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=getattr(exc, "status_code", 409), content=exc.to_response_body())


def _confirm_plasmid_link(state, chrom, dataset_id, contig, offset):
    from services.genome_loading import state_lock
    from services.plasmid_reconcile import apply_link, links_payload, map_sequence, sequence_md5
    from services.workspace_generation import (
        assert_workspace_not_publishing,
        check_request_generation,
        workspace_generation,
    )

    # R19-H03: Snapshot dataset object, map sequence digest, and workspace generation under
    # state_lock BEFORE reading BAM headers off-lock, then revalidate all three + publication
    # state atomically inside apply_link()!
    with state_lock(state):
        check_request_generation(state, context="Confirm plasmid link")
        assert_workspace_not_publishing(state, context="Confirm plasmid link")
        init_gen = workspace_generation(state)
        meta = dict((state.plasmid_metadata or {}).get(chrom) or {})
        if meta.get("source") != "plasmid_map":
            return {"success": False, "error": f"{chrom} is not a loaded plasmid map"}
        map_chrom = meta.get("map_chrom") or chrom
        map_meta = dict((state.plasmid_metadata or {}).get(map_chrom) or {})
        size = int(map_meta.get("size") or 0)
        expected_map_md5 = sequence_md5(map_sequence(state, map_chrom) or "")
        dataset = (state.datasets or {}).get(dataset_id)
        if dataset is None:
            return {"success": False, "error": f"Dataset not found: {dataset_id}"}
        ds_paths = list(dataset.paths or [dataset.path])

    lengths = {}
    try:
        from services.remote_sources.opening import open_alignment_file
        for path in ds_paths:
            with open_alignment_file(path, "rb", check_sq=False) as bam:
                lengths.update(zip(bam.references, bam.lengths))
    except Exception as exc:
        return {"success": False, "error": f"Could not read {dataset_id}: {exc}"}
    if contig not in lengths:
        return {"success": False, "error": f"{dataset_id} has no contig {contig}"}
    if int(lengths[contig]) != size:
        return {"success": False, "error": f"{contig} is {int(lengths[contig]):,} bp and {map_chrom} is {size:,} bp: they cannot be the same plasmid"}
    link = apply_link(
        state,
        map_chrom,
        dataset_id,
        contig,
        offset,
        method="confirmed",
        verified=False,
        detail="linked by you (same length; sequence not checked)",
        expect_map_md5=expected_map_md5,
        expect_dataset=dataset,
        expect_generation=init_gen,
        strict_conflict=True,
    )
    return {"success": True, "link": link, **links_payload(state, link["chrom"])}


@router.get("/api/plasmid/links")
async def plasmid_links_endpoint(chrom: str | None = None, state=Depends(get_state)):
    """Which datasets' contigs are linked to the plasmid maps (and the problems found)."""
    from services.plasmid_reconcile import links_payload
    return links_payload(state, chrom)


@router.post("/api/circular_chrom")
async def set_circular_chrom_endpoint(
    chrom: str,
    circular: bool = True,
    state=Depends(get_state),
):
    """Mark or unmark a loaded chromosome as circular."""
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.genome_loading import publishes_reference
    from services.workspace_generation import (
        WorkspaceReplacedError,
        assert_workspace_not_publishing,
        bump_workspace_mutation_rev,
        bump_workspace_reference_rev,
        check_request_generation,
    )

    @publishes_reference
    def mark(state):
        check_request_generation(state, context="Set circular chromosome")
        assert_workspace_not_publishing(state, context="Set circular chromosome")
        try:
            size = state._chrom_size_for(chrom)
            if not size:
                return {"success": False, "error": f"Chromosome not found: {chrom}"}
            if circular:
                if size > MAX_USER_CIRCULAR_CHROM_SIZE:
                    return {
                        "success": False,
                        "error": f"Manual circular mode is limited to chromosomes <= {MAX_USER_CIRCULAR_CHROM_SIZE:,} bp",
                    }
                state.set_circular_chrom(chrom, source="user", size=size)
            else:
                translated = state.translate_chrom(chrom) if hasattr(state, "translate_chrom") else chrom
                state.circular_chroms = {
                    key: meta for key, meta in (state.circular_chroms or {}).items()
                    if key not in {chrom, translated}
                }
                lin = set(getattr(state, "linear_chrom_overrides", None) or ())
                lin.add(str(translated or chrom))
                state.linear_chrom_overrides = lin
                state.refresh_circular_chrom_flags()
            bump_workspace_mutation_rev(state)
            bump_workspace_reference_rev(state)
            return {"success": True, "chrom": chrom, "circular": circular, "size": size}
        except Exception as exc:
            return {"success": False, "error": str(exc)}
    try:
        return await asyncio.to_thread(mark, state)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.get("/api/genomes")
async def get_genomes():
    """Get list of available online genomes."""
    return {"genomes": list_genomes()}


@router.post("/api/load_genome")
async def load_genome(
    genome_id: str,
    confirm_large: bool = False,
    request: Request = None,
    state=Depends(get_state),
):
    """Load an online genome (remote FASTA + cached GTF download).

    Runs blocking I/O (pysam, downloads, GTF parsing) in a thread pool
    to avoid freezing the event loop.

    Downloads have no size cap but a warning size (services/http_download.py): one over it that was not
    confirmed answers ``needs_confirmation`` with ``download`` (``url``, ``bytes``, ``threshold``) and changes
    nothing; ``confirm_large=true`` goes ahead. A download of unknown size that passed it is listed in
    ``download_warnings``.
    """
    if genome_id not in GENOME_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown genome: {genome_id}")
    from services.runtime import current_sandbox_id, get_public_mode
    if current_sandbox_id() is not None:
        # A tour tab owns its reference (copy-on-write): the demo's genome may load.
        from services.demo_data import demo_genomes
        if genome_id not in demo_genomes() | {getattr(state, 'current_genome', None)}:
            raise HTTPException(status_code=403, detail="A tour tab can only load the demos' genome")
    elif get_public_mode():
        # The genome is shared by every visitor: only the catalog's may load.
        from services.catalog_endpoint import catalog_genome
        if genome_id != catalog_genome() and genome_id != getattr(state, 'current_genome', None):
            raise HTTPException(status_code=403, detail="Only the catalog's genome can be loaded on a public server")
        from services.genome_loading import genome_already_loaded
        # (Pending-aware: a genome whose annotation waits for a download confirmation is not loaded yet.)
        if genome_already_loaded(state, genome_id):
            return {"success": True, "genome": genome_id, "message": "Genome already loaded"}

    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.runtime import allow_shared_writes
    from services.workspace_generation import WorkspaceReplacedError

    raw_pid = request.headers.get("X-FiberBrowser-Project-Id") if request is not None else None
    raw_prot = request.headers.get("X-FiberBrowser-Protection-Token") if request is not None else None

    def load():
        import secrets as _secrets
        from services.checkpoint_store import CheckpointStore, valid_project_id
        from services.checkpoints import (
            _claim_protection_tokens_for_op,
            _live_mutation_signature_locked,
            _release_protection_tokens,
            release_protection_token_for_request,
        )
        from services.genome_loading import state_lock
        from services.http_download import download_policy
        from services.workspace_generation import (
            assert_workspace_not_publishing,
            check_request_generation,
            workspace_generation,
            workspace_project_epoch,
            workspace_project_id,
            workspace_reference_rev,
        )

        from services.checkpoints import _release_protection_claim_for_continuation

        op_id = f"load-genome:{_secrets.token_urlsafe(8)}"
        claimed_tokens: list = []
        keep_prot_for_confirm = False
        continuation_sig = None
        continuation_gen = None
        continuation_tainted = False
        try:
            with state_lock(state):
                check_request_generation(state, context="Load genome")
                assert_workspace_not_publishing(state, context="Load genome")
                live_pid = workspace_project_id(state, create=False)
                if raw_pid and live_pid is not None and str(live_pid) != str(raw_pid).strip():
                    raise CheckpointRefusalError(
                        "project_switched",
                        "Workspace project changed before loading genome.",
                        status_code=409,
                        category="conflict",
                    )
                init_gen = workspace_generation(state)
                init_epoch = workspace_project_epoch(state)
                init_ref_rev = workspace_reference_rev(state)
                init_sig = _live_mutation_signature_locked(state)
            if raw_prot:
                prot_pid = str(raw_pid).strip() if raw_pid else (str(live_pid) if live_pid else None)
                if prot_pid and valid_project_id(prot_pid):
                    pstore = CheckpointStore(prot_pid)
                    claimed_tokens = _claim_protection_tokens_for_op(
                        state,
                        op_id,
                        pstore,
                        None,
                        owner_epoch=init_epoch,
                        owner_generation=init_gen,
                        expected_mutation_sig=init_sig,
                        expected_continuation_genome_id=genome_id,
                        is_continuation_confirm=bool(confirm_large),
                        explicit_token=raw_prot,
                        ttl_seconds=None,
                    )
            events: list = []
            with allow_shared_writes(), download_policy(confirmed=confirm_large, events=events):
                result = load_genome_blocking(
                    state,
                    genome_id,
                    GENOME_REGISTRY[genome_id],
                    expected_generation=init_gen,
                    expected_project_epoch=init_epoch,
                    expected_mutation_sig=init_sig if raw_prot else None,
                    expected_reference_rev=init_ref_rev,
                )
            post_install_sig = result.pop("_post_install_mutation_sig", None)
            post_install_gen = result.pop("_post_install_generation", None)
            large = [e for e in events if e["kind"] in ("large_confirmed", "large_unknown_size")]
            if large:
                result["download_warnings"] = large
            pending = next((e for e in events if e["kind"] == "confirm"), None)
            if pending is not None and not result.get("needs_confirmation"):
                result.update(needs_confirmation=True, download=pending)
            if result.get("success"):
                from services.panel_genomes import _close_panel_handles, release_main_genome
                detached_panels: list = []
                # R16-M04: Atomically verify post-install signature, release main-genome panel copies,
                # and snapshot continuation_sig under state_lock BEFORE off-lock record() & digest()!
                with state_lock(state):
                    if post_install_sig is not None and (
                        _live_mutation_signature_locked(state) != post_install_sig
                        or (post_install_gen is not None and workspace_generation(state) != post_install_gen)
                    ):
                        continuation_tainted = True
                    _, detached_panels = release_main_genome(state, defer_close=True)
                    continuation_sig = _live_mutation_signature_locked(state)
                    continuation_gen = workspace_generation(state)
                if detached_panels:
                    _close_panel_handles(detached_panels)
                from services.recent_genomes import record
                record(state)
                if result.get("fasta_path"):
                    from services.session_files import fasta_sequence_digest
                    result["reference_sequence_digest"] = fasta_sequence_digest(result["fasta_path"])
            if result.get("needs_confirmation"):
                # R14-M10 / R15-M07 / R16-M04: Rebind protection token for confirmation ONLY if
                # NO unrelated workspace mutation occurred between controlled phase-1 install and now!
                with state_lock(state):
                    live_sig_now = _live_mutation_signature_locked(state)
                    live_gen_now = workspace_generation(state)
                if result.get("success"):
                    if (
                        not continuation_tainted
                        and continuation_sig is not None
                        and live_sig_now == continuation_sig
                        and live_gen_now == continuation_gen
                    ):
                        keep_prot_for_confirm = True
                else:
                    if live_sig_now == init_sig and live_gen_now == init_gen:
                        continuation_sig = init_sig
                        continuation_gen = init_gen
                        keep_prot_for_confirm = True
            return result
        finally:
            if keep_prot_for_confirm and claimed_tokens:
                _release_protection_claim_for_continuation(
                    state,
                    claimed_tokens,
                    op_id=op_id,
                    new_mutation_sig=continuation_sig,
                    new_owner_generation=continuation_gen,
                    continuation_genome_id=genome_id,
                    continuation_confirm_only=True,
                )
            elif claimed_tokens:
                _release_protection_tokens(state, claimed_tokens, op_id=op_id)

    try:
        return await asyncio.to_thread(load)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.get("/api/genome/fasta_assembly")
def fasta_assembly_endpoint(path: str):
    """The assembly a local FASTA is, from its index's contig lengths (``.fai``; the FASTA itself is not opened),
    or null when it is no known assembly. A page restoring a remembered FASTA asks first: one of another assembly
    than the loaded data is not restored. Local only (not on a public server)."""
    from services.runtime import current_sandbox_id, get_public_mode
    if get_public_mode() or current_sandbox_id() is not None:
        raise HTTPException(status_code=403, detail="Not available here")
    if re.match(r"^[a-z][a-z0-9+.-]*://", path or ""):
        return {"exists": False, "assembly": None}
    from services.lab.paths import readable
    if not path or not readable(path) or not os.path.isfile(path):
        return {"exists": False, "assembly": None}  # on a lab server, outside the member's roots: not shown
    from services.assembly_fingerprint import Contig, fingerprint
    from services.recent_genomes import fai_contigs
    # The index through the confined reader: a .fai link outside the member's roots is never read.
    contigs = [Contig(name, length) for name, length in fai_contigs(path).items()]
    if not contigs:
        return {"exists": True, "assembly": None}
    fp = fingerprint(contigs, labels=[os.path.basename(path)])
    return {"exists": True, "assembly": fp.assembly if fp.kind == "genome" else None}


@router.post("/api/genome/reset_annotation")
async def reset_annotation(genome_id: str, confirm_large: bool = False, state=Depends(get_state)):
    """The registry genome's default annotation in place of the loaded one ("Reset to dm6 genes" in Reference &
    Tracks): from ~/.fiberhmm/genomes, else downloaded as a genome load downloads it (warning size, ``confirm_large``).
    The FASTA stays. Local work only: never on a public server or in a tour tab."""
    if genome_id not in GENOME_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown genome: {genome_id}")
    from services.runtime import current_sandbox_id, get_public_mode
    if get_public_mode() or current_sandbox_id() is not None:
        raise HTTPException(status_code=403, detail="The annotation can't be changed here")
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.genome_loading import load_genome_annotation_blocking, state_lock
    from services.workspace_generation import (
        WorkspaceReplacedError,
        assert_workspace_not_publishing,
        check_request_generation,
        workspace_generation,
        workspace_project_epoch,
        workspace_reference_rev,
    )

    def load():
        from services.http_download import download_policy
        with state_lock(state):
            check_request_generation(state, context="Reset annotation")
            assert_workspace_not_publishing(state, context="Reset annotation")
            init_gen = workspace_generation(state)
            init_epoch = workspace_project_epoch(state)
            init_ref_rev = workspace_reference_rev(state)
        events: list = []
        with download_policy(confirmed=confirm_large, events=events):
            result = load_genome_annotation_blocking(
                state,
                genome_id,
                GENOME_REGISTRY[genome_id],
                expected_generation=init_gen,
                expected_project_epoch=init_epoch,
                expected_reference_rev=init_ref_rev,
            )
        pending = next((e for e in events if e["kind"] == "confirm"), None)
        if pending is not None and not result.get("needs_confirmation"):
            result.update(needs_confirmation=True, download=pending)
        if result.get("success"):
            from services.recent_genomes import record
            record(state)
        return result

    try:
        return await asyncio.to_thread(load)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


def _one_token(request: Optional[Request]) -> None:
    """A status or Cancel naming its run by ``token`` names one (audit 63 e4): a repeated ``token=`` is refused, as a
    repeated ``download_token`` is, never read as its last value."""
    if request is None:
        return
    from urllib.parse import parse_qs
    values = parse_qs(request.scope.get("query_string", b"").decode("utf-8", "replace"), keep_blank_values=True).get("token")
    if values is not None and len(values) > 1:
        raise HTTPException(status_code=400, detail="token is given more than once: name one download")


@router.get("/api/genome/download_progress")
def genome_download_progress(genome_id: str, token: Optional[str] = None, request: Request = None):
    """A registry genome's download while a load, an annotation reset, a recent genome's open or a panel genome's
    attachment of it runs (services/download_progress.py): ``state`` (``idle``, ``running``, ``cancelling``,
    ``finished``), ``stage`` (``downloading``, ``decompressing``, ``indexing``), ``item`` (``sequence`` /
    ``genes``), ``bytes``, ``total`` (null when the server does not say), ``rate`` (bytes/s), ``url``. Polled by
    the page while its request is pending; the request's own answer says how it ended."""
    if genome_id not in GENOME_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown genome: {genome_id}")
    from services import download_progress
    _one_token(request)
    # ``token``: the run the request sent with that ``download_token`` joined (never a later run of the genome).
    try:
        return download_progress.status(genome_id, token)
    except download_progress.InvalidDownloadToken as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/genome/download_cancel")
def genome_download_cancel(genome_id: str, run: Optional[int] = None, token: Optional[str] = None,
                           request: Request = None):
    """Stop the genome's running download at its next chunk: the partial file is removed, the pending request
    answers ``cancelled`` and the loaded reference and annotation stay. Nothing running (or ``run`` given and another
    download running now): nothing happens. Local work only (a public server's genome is shared by every visitor)."""
    if genome_id not in GENOME_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown genome: {genome_id}")
    from services.runtime import current_sandbox_id, get_public_mode
    if get_public_mode() or current_sandbox_id() is not None:
        raise HTTPException(status_code=403, detail="Downloads can't be cancelled here")
    from services import download_progress
    _one_token(request)
    # ``run``: the download the Cancel was pressed for (its status's ``run``); a later one is left alone.
    # ``token``: the run of the request sent with that ``download_token`` (before it started: when it starts).
    try:
        return download_progress.cancel(genome_id, run=run, token=token)
    except download_progress.InvalidDownloadToken as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------------------------------------------------------------------------
# Recent and pinned genomes (services/recent_genomes.py): local work only
# ---------------------------------------------------------------------------

def _refuse_recent() -> None:
    from services.runtime import current_sandbox_id, get_public_mode
    if get_public_mode() or current_sandbox_id() is not None:
        raise HTTPException(status_code=403, detail="Recent genomes aren't available here")


@router.get("/api/recent_genomes")
def recent_genomes_endpoint(limit: int | None = None):
    """Pinned genomes (in pin order) and the most recent others (``recent_genomes_max``, default 8)."""
    _refuse_recent()
    from services.recent_genomes import listing
    return listing(limit)


@router.post("/api/recent_genomes/remove")
def recent_genomes_remove(key: str = Body(..., embed=True)):
    _refuse_recent()
    from services.recent_genomes import remove
    return remove(key)


@router.post("/api/recent_genomes/clear")
def recent_genomes_clear():
    """Every recent entry goes; pinned ones stay."""
    _refuse_recent()
    from services.recent_genomes import clear_recent
    return clear_recent()


@router.post("/api/recent_genomes/pin")
def recent_genomes_pin(key: str = Body(..., embed=True), pinned: bool = Body(True, embed=True)):
    _refuse_recent()
    from services.recent_genomes import set_pinned
    try:
        return set_pinned(key, pinned)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


@router.post("/api/recent_genomes/reorder")
def recent_genomes_reorder(keys: list[str] = Body(..., embed=True)):
    _refuse_recent()
    from services.recent_genomes import reorder_pinned
    return reorder_pinned(keys)


@router.post("/api/recent_genomes/open")
async def recent_genomes_open(key: str = Body(..., embed=True), confirm_large: bool = Body(False, embed=True),
                              state=Depends(get_state)):
    """Load a pinned or recent genome in one step: a registry genome through the genome load (its cache, its
    annotation), a local FASTA with its paired annotation. What is already loaded is kept (no re-download, no
    reload). A missing file is reported, never asked for.

    Stages all FASTA/GTF/realpath I/O strictly OFF locks and revalidates workspace generation and project
    epoch before installing (R15-M05, R15-H10).
    """
    _refuse_recent()
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import WorkspaceReplacedError

    def load():
        # R16-M06: Run recent_genomes.find(key) strictly inside the worker thread (off asyncio event loop).
        from services.recent_genomes import find, record
        entry = find(key)
        if entry is None:
            return {"success": False, "error": "Not in your recent genomes"}

        from services.genome_loading import _close_handle_off_lock, reference_write_lock, state_lock
        from services.http_download import download_policy
        from services.session_files import fasta_sequence_digest
        from services.workspace_generation import (
            assert_workspace_not_publishing,
            bump_workspace_mutation_rev,
            bump_workspace_reference_rev,
            check_request_generation,
            workspace_generation,
            workspace_project_epoch,
            workspace_reference_rev,
        )
        from state.browser_state import BrowserState

        with state_lock(state):
            check_request_generation(state, context="Open recent genome")
            assert_workspace_not_publishing(state, context="Open recent genome")
            init_gen = workspace_generation(state)
            init_epoch = workspace_project_epoch(state)
            init_ref_rev = workspace_reference_rev(state)
            cur_fasta_loaded = getattr(state, "fasta", None) is not None
            cur_fasta_path = getattr(state, "fasta_path", None)
            init_fasta_id = id(getattr(state, "fasta", None))
            cur_gtf_loaded = getattr(state, "gtf_data", None) is not None
            cur_gtf_path = getattr(state, "gtf_path", None)

        if entry.get("kind") == "registry":
            gid = entry.get("genome_id")
            if gid not in GENOME_REGISTRY:
                return {"success": False, "error": f"Unknown genome: {gid}"}
            events: list = []
            from services.runtime import allow_shared_writes
            with allow_shared_writes(), download_policy(confirmed=confirm_large, events=events):
                result = load_genome_blocking(
                    state,
                    gid,
                    GENOME_REGISTRY[gid],
                    expected_generation=init_gen,
                    expected_project_epoch=init_epoch,
                    expected_reference_rev=init_ref_rev,
                )
            result.pop("_post_install_mutation_sig", None)
            result.pop("_post_install_generation", None)
            pending = next((e for e in events if e["kind"] == "confirm"), None)
            if pending is not None and not result.get("needs_confirmation"):
                result.update(needs_confirmation=True, download=pending)
            if result.get("success"):
                from services.panel_genomes import release_main_genome
                release_main_genome(state)
                record(state)
                if result.get("fasta_path"):
                    result["reference_sequence_digest"] = fasta_sequence_digest(result["fasta_path"])
            return result

        fasta, gtf = entry.get("fasta"), entry.get("gtf")
        if not fasta or not os.path.isfile(fasta):
            return {"success": False, "missing": True, "error": f"File not found: {fasta}"}
        access = path_access_error(fasta, original_path=fasta, expected="file")
        if access:
            return {"success": False, "error": access}

        # Strictly OFF locks: canonicalize paths, stage FASTA, and parse GTF (R15-M05).
        target_fasta_real = os.path.realpath(fasta)
        already_fasta = bool(
            cur_fasta_loaded
            and cur_fasta_path
            and "://" not in str(cur_fasta_path)
            and os.path.realpath(str(cur_fasta_path)) == target_fasta_real
        )
        use_staged_fasta = (
            isinstance(state, BrowserState)
            and hasattr(state, "stage_fasta_off_lock")
            and "_load_fasta" not in getattr(state, "__dict__", {})
            and type(state)._load_fasta is BrowserState._load_fasta
        )
        staged_fasta = None
        fasta_err = None
        retired_fasta = None
        staged_gtf_data = None
        gtf_status = "none"
        gtf_error = None
        try:
            if not already_fasta and use_staged_fasta:
                staged_fasta, fasta_err = state.stage_fasta_off_lock(fasta)

            if gtf and os.path.isfile(gtf):
                target_gtf_real = os.path.realpath(gtf)
                already_gtf = bool(
                    cur_gtf_loaded
                    and cur_gtf_path
                    and os.path.realpath(str(cur_gtf_path)) == target_gtf_real
                )
                if already_gtf:
                    gtf_status = "already"
                else:
                    from services.gene_annotations import load_gtf
                    staged_gtf_data = load_gtf(gtf)
                    gtf_status = "staged"
            elif gtf:
                gtf_status = "missing"
                gtf_error = f"Annotation not found: {gtf}"

            result = {"success": False, "fasta_path": fasta}
            with reference_write_lock(state):
                check_request_generation(state, context="Open recent genome")
                assert_workspace_not_publishing(state, context="Open recent genome")
                cur_gen = workspace_generation(state)
                if cur_gen != init_gen:
                    raise WorkspaceReplacedError(
                        init_gen,
                        cur_gen,
                        "Workspace was replaced while opening recent genome.",
                    )
                cur_epoch = workspace_project_epoch(state)
                if cur_epoch != init_epoch:
                    raise CheckpointRefusalError(
                        "project_switched",
                        "Workspace project changed while opening recent genome.",
                        status_code=409,
                        category="conflict",
                    )
                if workspace_reference_rev(state) != init_ref_rev:
                    raise CheckpointRefusalError(
                        "reference_changed",
                        "Active reference or annotation changed while opening recent genome.",
                        status_code=409,
                        category="conflict",
                    )
                if already_fasta:
                    if (
                        getattr(state, "fasta", None) is None
                        or getattr(state, "fasta_path", None) != cur_fasta_path
                        or id(getattr(state, "fasta", None)) != init_fasta_id
                    ):
                        raise CheckpointRefusalError(
                            "reference_changed",
                            "Active FASTA changed while opening recent genome.",
                            status_code=409,
                            category="conflict",
                        )
                    result["already_loaded"] = True
                elif use_staged_fasta:
                    if fasta_err is not None or staged_fasta is None:
                        state.fasta_error = fasta_err or "Failed to load FASTA"
                        return {"success": False, "error": state.fasta_error}
                    retired_fasta = state.install_staged_fasta_locked(staged_fasta)
                    staged_fasta = None
                    state.reference_pairs = None
                    state.fasta_error = None
                else:
                    err = state._load_fasta(fasta)
                    if err is not None or state.fasta is None:
                        state.fasta_error = err or "Failed to load FASTA"
                        return {"success": False, "error": state.fasta_error}
                    state.reference_pairs = None
                    state.fasta_error = None
                result["fasta_loaded"] = True
                if gtf_status == "staged":
                    state.gtf_data = staged_gtf_data
                    state.gtf_path = gtf
                    result["gtf_loaded"] = True
                elif gtf_status == "already":
                    result["gtf_loaded"] = True
                elif gtf_status == "missing":
                    result["gtf_loaded"] = False
                    result["gtf_error"] = gtf_error
                result["success"] = True
                result["genome_id"] = getattr(state, "current_genome", None)
                transcripts = (getattr(state, "gtf_data", None) or {}).get("transcripts") if getattr(state, "gtf_data", None) else None
                result["gene_count"] = len(transcripts) if transcripts is not None else 0
                if not already_fasta or gtf_status == "staged":
                    bump_workspace_mutation_rev(state)
                    bump_workspace_reference_rev(state)
            if retired_fasta is not None:
                _close_handle_off_lock(state, retired_fasta)
                retired_fasta = None
            result["reference_sequence_digest"] = fasta_sequence_digest(fasta)
            record(state)
            return result
        finally:
            if staged_fasta is not None:
                BrowserState.dispose_staged_fasta(staged_fasta)
            if retired_fasta is not None:
                _close_handle_off_lock(state, retired_fasta)

    try:
        return await asyncio.to_thread(load)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.get("/api/genome/check")
def genome_check_endpoint(state=Depends(get_state)):
    """Whether each loaded dataset fits the loaded genome, and the registry
    genome its header points to (services/genome_check.py). Report only: on a
    public server ``can_load_genomes`` is false and nothing is offered."""
    from services.genome_check import genome_check
    return genome_check(state)


@router.get("/api/cache/status")
async def get_cache_status():
    """Return what metadata and genome files are cached for each genome."""
    from services.external_ucsc import _disk_cache
    return get_genome_cache_status(disk_cache=_disk_cache)


@router.get("/api/reference_pairs")
def reference_pairs_endpoint(state=Depends(get_state)):
    pairs = getattr(state, 'reference_pairs', None)
    if not pairs and getattr(state, 'fasta_path', None):
        pairs = [dict(fasta=state.fasta_path, annotation=getattr(state, 'gtf_path', None))]
    return {"pairs": pairs or []}


@router.post("/api/reference_pairs")
async def load_reference_pairs_endpoint(pairs: list[dict[str, str | None]] = Body(...), state=Depends(get_state)):
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.genome_loading import _close_handle_off_lock, reference_write_lock, state_lock
    from services.reference_collection import (
        dispose_staged_reference_pairs,
        install_staged_reference_pairs_locked,
        stage_reference_pairs_off_lock,
    )
    from services.workspace_generation import (
        WorkspaceReplacedError,
        assert_workspace_not_publishing,
        bump_workspace_mutation_rev,
        bump_workspace_reference_rev,
        check_request_generation,
        workspace_generation,
        workspace_project_epoch,
        workspace_reference_rev,
    )

    def _run():
        with state_lock(state):
            check_request_generation(state, context="Load reference pairs")
            assert_workspace_not_publishing(state, context="Load reference pairs")
            init_gen = workspace_generation(state)
            init_epoch = workspace_project_epoch(state)
            init_ref_rev = workspace_reference_rev(state)

        staged = stage_reference_pairs_off_lock(pairs)
        retired_fasta = None
        installed_pairs = None
        try:
            with reference_write_lock(state):
                check_request_generation(state, context="Load reference pairs")
                assert_workspace_not_publishing(state, context="Load reference pairs")
                cur_gen = workspace_generation(state)
                if cur_gen != init_gen:
                    raise WorkspaceReplacedError(
                        init_gen,
                        cur_gen,
                        "Workspace was replaced while loading reference pairs.",
                    )
                cur_epoch = workspace_project_epoch(state)
                if cur_epoch != init_epoch:
                    raise CheckpointRefusalError(
                        "project_switched",
                        "Workspace project changed while loading reference pairs.",
                        status_code=409,
                        category="conflict",
                    )
                if workspace_reference_rev(state) != init_ref_rev:
                    raise CheckpointRefusalError(
                        "reference_changed",
                        "Active reference or annotation changed while loading reference pairs.",
                        status_code=409,
                        category="conflict",
                    )
                result, retired_fasta = install_staged_reference_pairs_locked(state, staged)
                staged = None
                installed_pairs = list(getattr(state, "reference_pairs", None) or pairs or ())
                bump_workspace_mutation_rev(state)
                bump_workspace_reference_rev(state)
            if isinstance(result, dict) and installed_pairs:
                from services.session_files import fasta_collection_sequence_digest
                result["reference_sequence_digest"] = fasta_collection_sequence_digest(installed_pairs)
            return result
        finally:
            if staged is not None:
                dispose_staged_reference_pairs(staged)
            if retired_fasta is not None:
                _close_handle_off_lock(state, retired_fasta)

    try:
        return await asyncio.to_thread(_run)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())
    except Exception as error:
        return {"success": False, "error": str(error)}


# ---------------------------------------------------------------------------
# A dataset on another assembly, with its own reference (services/panel_genomes.py)
# ---------------------------------------------------------------------------

def _refuse_panel_genomes() -> None:
    """Loading a reference is local work: never on a public server or in a tour tab."""
    from services.runtime import current_sandbox_id, get_public_mode
    if get_public_mode() or current_sandbox_id() is not None:
        raise HTTPException(status_code=403, detail="Loading a reference for one dataset isn't available here")


@router.get("/api/panel_genomes")
def panel_genomes_endpoint(state=Depends(get_state)):
    """The references loaded besides the main genome, and which datasets use them."""
    from services.panel_genomes import payload
    return payload(state)


@router.post("/api/panel_genomes/attach")
def attach_panel_genome_endpoint(
    dataset_ids: list[str] = Body(..., embed=True),
    genome_id: str | None = Body(None, embed=True),
    fasta_path: str | None = Body(None, embed=True),
    gtf_path: str | None = Body(None, embed=True),
    contigs: bool = Body(False, embed=True),
    span: int = Body(10_000, embed=True),
    confirm_large: bool = Body(False, embed=True),
    state=Depends(get_state),
):
    """Give these datasets a reference of their own (a registry genome, a FASTA
    and annotation, or their own contigs). The genome is loaded once and shared
    by every dataset on it; the main genome is unchanged. Returns the reference
    and each dataset's best-covered window on it (where its panel opens).

    A registry download over the warning size asks first, as /api/load_genome does: unconfirmed, the answer has
    ``needs_confirmation`` and ``download`` (``url``, ``bytes``, ``threshold``). Its FASTA: nothing is attached.
    Its annotation: the sequence is attached and the annotation waits (``genome.annotation_pending``).
    ``confirm_large=true`` goes ahead (the retry finishes the same reference)."""
    _refuse_panel_genomes()
    from services.panel_genomes import attach, is_view
    if is_view(state):
        raise HTTPException(status_code=400, detail="panel_genome does not apply here")
    paths = {}
    for name, raw in (("fasta_path", fasta_path), ("gtf_path", gtf_path)):
        if not raw:
            continue
        path = normalize_local_path(raw)
        error = path_access_error(path, original_path=raw, expected="file")
        if error:
            return {"success": False, "error": error}
        paths[name] = path
    if genome_id and genome_id not in GENOME_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown genome: {genome_id}")
    from services.checkpoint_schema import CheckpointRefusalError
    from services.http_download import download_policy
    from services.workspace_generation import WorkspaceReplacedError
    events: list = []
    try:
        with download_policy(confirmed=bool(confirm_large), events=events):
            result = attach(state, list(dataset_ids or []), genome_id=genome_id, contigs=bool(contigs),
                            span=span, **paths)
        large = [e for e in events if e.get("kind") in ("large_confirmed", "large_unknown_size")]
        if large:
            result["download_warnings"] = large
        return result
    except CheckpointRefusalError as exc:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=getattr(exc, "status_code", 409), content=exc.to_response_body())
    except (HTTPException, WorkspaceReplacedError):
        raise
    except KeyError as exc:
        return {"success": False, "error": str(exc.args[0] if exc.args else exc)}
    except Exception as exc:
        return {"success": False, "error": str(exc)}


@router.post("/api/panel_genomes/detach")
def detach_panel_genome_endpoint(dataset_ids: list[str] = Body(..., embed=True), state=Depends(get_state)):
    """These datasets use the main genome again (a reference no dataset uses is closed)."""
    from services.panel_genomes import detach
    return detach(state, list(dataset_ids or []))


@router.get("/api/reference/genome_declarations")
def genome_declarations_endpoint(state=Depends(get_state)):
    """Every genome declared for a FASTA in this session (the page's autosave keeps them)."""
    from services import motifs as motif_service
    return {"declarations": motif_service.list_declarations(state),
            "revision": motif_service.declaration_revision(state)}


@router.post("/api/reference/genome_declarations")
def restore_genome_declarations_endpoint(declarations: list[dict] = Body(..., embed=True), state=Depends(get_state)):
    """Put back declarations saved with the page's session (Reopen / Restore): saved ones are set, none cleared."""
    from services import motifs as motif_service
    if get_public_mode():
        raise HTTPException(status_code=403, detail="Not available on a public server")
    known = set(motif_service.GENOME_TO_JASPAR_SPECIES) | set(GENOME_REGISTRY)
    valid = [d for d in declarations or [] if isinstance(d, dict) and d.get("genome") in known and d.get("fasta_path")]
    changed = motif_service.restore_declarations(state, valid)
    return {"success": True, "changed": changed, "declarations": motif_service.list_declarations(state),
            "revision": motif_service.declaration_revision(state)}


@router.post("/api/reference/declare_genome")
def declare_genome_endpoint(genome: str | None = Body(None, embed=True), state=Depends(get_state)):
    """Say which genome a custom FASTA's sequence comes from (an insert, a construct, a contig), so
    genome-keyed features (JASPAR motif species, TE library) use it; its coordinates stay its own and
    nothing is mapped onto it. With ``panel_genome=<key>``, a panel's reference; ``genome: null`` clears it."""
    from services import motifs as motif_service
    if get_public_mode():
        raise HTTPException(status_code=403, detail="Not available on a public server")
    genome = (genome or "").strip() or None
    if genome and genome not in motif_service.GENOME_TO_JASPAR_SPECIES and genome not in GENOME_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Unknown genome: {genome}")
    fasta_path = motif_service.declare_genome(state, genome)
    if fasta_path is None:
        return {"success": False, "error": "Load a FASTA first: a genome is declared for a FASTA's sequences."}
    species, inferred = motif_service.jaspar_genome(state)
    taxid = motif_service.GENOME_TO_JASPAR_SPECIES.get(species or "")
    return {"success": True, "genome": genome, "fasta_path": fasta_path,
            "revision": motif_service.declaration_revision(state),
            "jaspar_species": {"genome": species, "taxid": taxid, "inferred": inferred,
                               "name": motif_service.JASPAR_SPECIES_NAMES.get(taxid)} if taxid else None}
