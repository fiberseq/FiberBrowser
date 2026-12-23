"""Dataset management, S3, file upload, and chromosome listing endpoints.

Extracted from server.py.
"""
from __future__ import annotations

from fastapi import APIRouter, Query, Depends, HTTPException, Request, UploadFile, File
from fastapi.responses import JSONResponse
from typing import Optional

from models.requests import (
    AddDatasetRequest,
    DatasetChemistryRequest,
    MergeDatasetsRequest,
    PopOutClustersRequest,
    RefreshReadPoolRequest,
    RestoreReadPoolRequest,
    UnmergeDatasetsRequest,
)
from state.dependencies import get_jupyter_state, get_state
from services.dataset_endpoint import (
    add_dataset_for_request,
    add_grouped_datasets_for_request,
    merge_datasets_for_request,
    unmerge_dataset_for_request,
    launch_drop_window_for_state,
    upload_general_file_for_request,
)
from services.dataset_registration import refresh_dataset_capabilities
from services.query_params import resolve_dataset_id
from services.s3_endpoint import (
    configure_s3_for_request,
    get_presigned_url_for_request,
    get_s3_status_payload,
    list_s3_bucket_for_request,
    test_s3_access_for_request,
)

import asyncio
import os
import threading

router = APIRouter(tags=["datasets"])

# Opening a file may build its index first (minutes for a large unindexed BAM): that part runs off the
# event loop, one at a time, so the page (its other panels, the Library) stays live; registering the
# dataset stays on the loop (it is published before its layers are known, so no other request may run
# in between).
_INDEX_LOCK = threading.Lock()


def _prepare(req) -> None:
    from services.dataset_endpoint import prepare_local_indexes_for_request
    with _INDEX_LOCK:
        prepare_local_indexes_for_request(req)


@router.get("/api/chroms")
async def get_chroms(state=Depends(get_state)):
    """Get chromosome list. Response is cached for 1 hour as it rarely changes."""
    plasmids = getattr(state, "plasmid_metadata", None) or {}
    data = {
        "chroms": [
            {
                "name": c.name,
                "size": c.size,
                "circular": bool(getattr(c, "circular", False)),
                "circular_source": getattr(c, "circular_source", None),
                # A loaded plasmid map, circular or linear.
                "plasmid": c.name in plasmids,
            }
            for c in state.chroms
        ]
    }
    return JSONResponse(content=data, headers={"Cache-Control": "max-age=3600"})


@router.get("/api/datasets")
async def get_datasets(request: Request = None, state=Depends(get_state)):
    """Get list of loaded datasets, each with whether it fits the loaded genome
    (``genome_check``: its assembly and a status; services/genome_check.py) and
    the exact ``workspace_generation`` the dataset list belongs to."""
    from services.checkpoint_schema import CheckpointRefusalError, check_lab_session_identity
    try:
        check_lab_session_identity(request)
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())
    from services.genome_check import dataset_genome_summaries
    from services.genome_loading import state_lock
    from services.panel_genomes import dataset_genome
    from services.sessions_endpoint import workspace_state
    from services.workspace_generation import WorkspaceReplacedError, workspace_generation

    ws = workspace_state(state)

    def _snapshot():
        # Warm header-derived genome summaries on the base workspace (never a stale shallow-copied
        # panel GenomeView!) outside state_lock, then snapshot (datasets, workspace_generation)
        # atomically under state_lock(ws).
        last_before = workspace_generation(ws)
        last_after = last_before
        for _ in range(3):
            gen_warm = workspace_generation(ws)
            summaries = dataset_genome_summaries(ws)
            with state_lock(ws):
                gen_before = workspace_generation(ws)
                if gen_before != gen_warm:
                    last_before, last_after = gen_warm, gen_before
                    continue
                order = list(ws.dataset_order)
                snapped = [
                    (did, ws.datasets[did], dataset_genome(ws, did))
                    for did in order
                    if did in ws.datasets
                ]
            # Serialize dataset dicts (file_identity / read_group_samples os.stat) strictly OUTSIDE state_lock (R9-M01).
            items = [
                {
                    **ds.to_dict(),
                    **({"genome_check": summaries[did]} if did in summaries else {}),
                    **({"genome": dgen} if dgen else {}),
                }
                for did, ds, dgen in snapped
            ]
            with state_lock(ws):
                gen_after = workspace_generation(ws)
                last_before, last_after = gen_before, gen_after
                if gen_after == gen_before:
                    return {"datasets": items, "workspace_generation": gen_after}
        raise WorkspaceReplacedError(last_before, last_after)

    try:
        return await asyncio.to_thread(_snapshot)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.post("/api/datasets/add")
async def add_dataset(req: AddDatasetRequest,
    state=Depends(get_state)):
    """Add a new dataset (BigBed file(s), directory, BAM file, or remote URL).

    Supports:
    - Local file paths (absolute or relative)
    - Remote HTTP/HTTPS URLs for BAM or BigBed files
    - Lists of paths or URLs for multiple files

    For remote BAM files, the server must support byte-range requests
    and have an index (.bai) available at the same URL + '.bai'.
    """
    await asyncio.to_thread(_prepare, req)
    # In a worker: a failed add removes what it registered (state.remove_dataset prunes panel references,
    # which takes the process-wide registry lock).
    from fastapi.responses import JSONResponse
    from services.workspace_generation import WorkspaceReplacedError
    try:
        return await asyncio.to_thread(add_dataset_for_request, state, req)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())


@router.get("/api/demo")
async def get_demo(demo: Optional[str] = None, state=Depends(get_state)):
    """The bundled demo dataset the guided tour uses: available here?, its region, loaded id
    (the main demo's, or ``?demo=<id>``'s), and every bundled demo under ``demos``."""
    from services.demo_data import DEMOS, demo_info
    if demo and demo not in DEMOS:
        raise HTTPException(status_code=404, detail=f"No demo dataset called {demo!r}")
    return demo_info(state, demo)


@router.post("/api/demo/load")
async def load_demo_dataset(demo: Optional[str] = None, state=Depends(get_state)):
    """Load a bundled demo dataset (once; the main demo, or ``?demo=<id>``); returns its id
    and the region to show. In a tour tab it also loads the demo's genome from the local
    cache (seconds), so it runs off the event loop."""
    import asyncio
    from services.demo_data import load_demo
    return await asyncio.to_thread(load_demo, state, demo)


@router.post("/api/datasets/add_grouped")
async def add_grouped_datasets(req: AddDatasetRequest,
    state=Depends(get_state)):
    """Add multiple files, pairing BigBed layer companions into one dataset each.

    Use this for a multi-file selection: BigBed files belonging to the same
    sample (e.g. *_footprint.bb / *_tf.bb / *_msp.bb) collapse into a single
    layered dataset, while unrelated files and BAMs each load separately.
    Returns {"success", "datasets": [...]}.
    """
    await asyncio.to_thread(_prepare, req)
    return await asyncio.to_thread(add_grouped_datasets_for_request, state, req)


@router.post("/api/datasets/add_url")
async def add_dataset_url(url: str, label: Optional[str] = None, state=Depends(get_state)):
    """Add a remote dataset from a URL (convenience endpoint).

    This is a simplified endpoint specifically for adding remote URLs.
    The main /api/datasets/add endpoint also supports URLs.
    """
    return await asyncio.to_thread(add_dataset_for_request, state, AddDatasetRequest(url=url, label=label))


@router.delete("/api/datasets/{dataset_id}")
async def remove_dataset(
    dataset_id: str,
    request: Request = None,
    protection_token: Optional[str] = Query(None),
    expected_project_id: Optional[str] = Query(None),
    state=Depends(get_state),
):
    """Remove a dataset (generation & project bound inside worker state_lock, R11-H11)."""
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import WorkspaceReplacedError

    raw_pid = expected_project_id or (request.headers.get("X-FiberBrowser-Project-Id") if request is not None else None)
    raw_prot = protection_token or (request.headers.get("X-FiberBrowser-Protection-Token") if request is not None else None)

    def _run_remove():
        import secrets as _secrets
        from services.checkpoint_store import CheckpointStore, valid_project_id
        from services.checkpoints import (
            _claim_protection_tokens_for_op,
            _live_mutation_signature_locked,
            _release_protection_tokens,
            release_protection_token_for_request,
        )
        from services.genome_loading import state_lock
        from services.read_pools import release_artifact_ref
        from services.workspace_generation import (
            check_request_generation,
            workspace_generation,
            workspace_project_epoch,
            workspace_project_id,
        )
        detached_pool = None
        op_id = f"ds-remove:{_secrets.token_urlsafe(8)}"
        claimed_tokens: list = []
        detached_pool = None
        detached_handles: list = []
        try:
            with state_lock(state):
                from services.workspace_generation import assert_workspace_not_publishing
                check_request_generation(state, context="Remove dataset")
                assert_workspace_not_publishing(state, context="Remove dataset")
                live_pid = workspace_project_id(state, create=False)
                if raw_pid:
                    if live_pid is not None and str(live_pid) != str(raw_pid).strip():
                        raise CheckpointRefusalError(
                            "project_switched",
                            "Workspace project changed before dataset removal; cancelled to protect the current project.",
                            status_code=409,
                            category="conflict",
                        )
                resolved_id = resolve_dataset_id(state, dataset_id)
                if not resolved_id or resolved_id not in state.datasets:
                    return {"success": False, "error": "No dataset loaded"}
                target_ds = state.datasets[resolved_id]
                live_gen = workspace_generation(state)
                live_epoch = workspace_project_epoch(state)
                live_sig = _live_mutation_signature_locked(state)
                if not raw_prot:
                    detached_pool, detached_handles = state._remove_dataset_locked(resolved_id)
            if raw_prot:
                # Bind destructive removal to the exact protected workspace mutation signature &
                # dataset object identity BEFORE removing (R12-H10)! Claim off-lock to keep
                # store I/O strictly outside state_lock(state).
                prot_pid = str(raw_pid).strip() if raw_pid else (str(live_pid) if live_pid else None)
                if prot_pid and valid_project_id(prot_pid):
                    pstore = CheckpointStore(prot_pid)
                    claimed_tokens = _claim_protection_tokens_for_op(
                        state,
                        op_id,
                        pstore,
                        None,
                        owner_epoch=live_epoch,
                        owner_generation=live_gen,
                        expected_mutation_sig=live_sig,
                        explicit_token=raw_prot,
                        ttl_seconds=None,
                    )
                with state_lock(state):
                    check_request_generation(state, context="Remove dataset")
                    if (
                        workspace_generation(state) != live_gen
                        or workspace_project_epoch(state) != live_epoch
                        or state.datasets.get(resolved_id) is not target_ds
                        or _live_mutation_signature_locked(state) != live_sig
                    ):
                        raise CheckpointRefusalError(
                            "workspace_mutated",
                            "Workspace dataset changed after safety backup was captured; refusing to remove a replacement dataset.",
                            status_code=409,
                            category="conflict",
                        )
                    detached_pool, detached_handles = state._remove_dataset_locked(resolved_id)
            from services.file_handles import close_detached_handles
            close_detached_handles(detached_handles)
            if detached_pool is not None:
                release_artifact_ref(detached_pool.artifact_key, detached_pool.materialized_dir)
            return {"success": True}
        finally:
            if claimed_tokens:
                _release_protection_tokens(state, claimed_tokens, op_id=op_id)
            elif raw_prot:
                try:
                    release_protection_token_for_request(state, raw_prot, project_id=raw_pid)
                except Exception:
                    pass

    try:
        return await asyncio.to_thread(_run_remove)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.post("/api/datasets/{dataset_id}/refresh_capabilities")
async def refresh_dataset_capabilities_endpoint(dataset_id: str,
    state=Depends(get_state)):
    """Re-detect available dataset layers and clear stale read caches."""
    try:
        resolved_id = resolve_dataset_id(state, dataset_id)
        if not resolved_id:
            return {"success": False, "error": f"Dataset not found: {dataset_id}"}
        dataset = refresh_dataset_capabilities(state, resolved_id)
        return {
            "success": True,
            "dataset": dataset.to_dict(),
            "available_layers": dataset.available_layers,
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


@router.get("/api/datasets/with_contig")
def datasets_with_contig_route(chrom: str, state=Depends(get_state)):
    """Datasets whose files have this contig (where a plasmid's reads are)."""
    from services.dataset_contigs import datasets_with_contig
    return {"chrom": chrom, "dataset_ids": datasets_with_contig(state, chrom)}


@router.get("/api/datasets/{dataset_id}/assembly")
def dataset_assembly_route(dataset_id: str, state=Depends(get_state)):
    """The assembly this dataset was aligned to (from its header) and how it
    fits the loaded reference: status, message, evidence and the registry
    genome to load, if any. Report only; nothing is loaded."""
    from fastapi import HTTPException
    from services.genome_check import check_dataset
    resolved_id = resolve_dataset_id(state, dataset_id)
    if not resolved_id or resolved_id not in (state.datasets or {}):
        raise HTTPException(status_code=404, detail=f"Dataset not found: {dataset_id}")
    return check_dataset(state, resolved_id)


@router.post("/api/datasets/{dataset_id}/chemistry")
def set_dataset_chemistry(dataset_id: str, req: DatasetChemistryRequest,
    state=Depends(get_state)):
    """Set session metadata when source files do not declare assay chemistry."""
    resolved_id = resolve_dataset_id(state, dataset_id)
    if not resolved_id:
        return {"success": False, "error": f"Dataset not found: {dataset_id}"}
    dataset = state.datasets[resolved_id]
    chemistry = req.chemistry
    from pysam import SamtoolsError
    from services.chemistry_metadata import DECLARATIONS, save_bam_chemistry, inspect_dataset_chemistry
    saved_paths = []
    from services.runtime import get_public_mode
    if req.persist and get_public_mode():
        return {"success": False, "error": "Saving chemistry into the BAM is disabled on a public server."}
    if req.persist:
        if getattr(dataset, "read_pool", None):
            return {
                "success": False,
                "error": "Cannot write persistent chemistry headers into a managed cluster pop-out BAM; update the source dataset instead.",
            }
        if dataset.data_type != "bam":
            return {"success": False, "error": "Persistent chemistry metadata currently supports BAM datasets."}
        try:
            saved_paths = save_bam_chemistry(dataset.paths or [dataset.path], chemistry, req.platform)
        except (OSError, ValueError, RuntimeError, SamtoolsError) as error:
            return {"success": False, "error": str(error)}
    previous = dict(getattr(dataset, "chemistry_metadata", {}) or {})
    dataset.consensus_chemistry = chemistry
    dataset.chemistry_metadata = {
        **previous,
        "chemistry": chemistry,
        "source": "user-selection",
        "status": "declared",
        "message": "Assay chemistry selected in the Footprints dataset setup tab.",
        "declaration": {**DECLARATIONS[chemistry], **({"platform": req.platform} if req.platform else {})},
    }
    if req.persist:
        dataset.chemistry_metadata = inspect_dataset_chemistry(dataset.paths or [dataset.path])
        from services.dataset_registration import invalidate_dataset_caches
        invalidate_dataset_caches(state, resolved_id)
    from services.workspace_generation import bump_workspace_mutation_rev
    bump_workspace_mutation_rev(state)
    return {"success": True, "dataset": dataset.to_dict(), "saved_paths": saved_paths}


@router.post("/api/datasets/merge")
async def merge_datasets(
    req: MergeDatasetsRequest,
    request: Request = None,
    state=Depends(get_state),
):
    """Merge 2+ datasets into one multi-file dataset."""
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.checkpoints import release_protection_token_for_request
    from services.workspace_generation import WorkspaceReplacedError

    raw_pid = request.headers.get("X-FiberBrowser-Project-Id") if request is not None else None
    raw_prot = request.headers.get("X-FiberBrowser-Protection-Token") if request is not None else None

    def _run():
        import secrets as _secrets
        from services.checkpoint_store import CheckpointStore, valid_project_id
        from services.checkpoints import (
            _claim_protection_tokens_for_op,
            _live_mutation_signature_locked,
            _release_protection_tokens,
        )
        from services.genome_loading import state_lock
        from services.workspace_generation import (
            check_request_generation,
            workspace_generation,
            workspace_project_epoch,
            workspace_project_id,
        )
        op_id = f"ds-merge:{_secrets.token_urlsafe(8)}"
        claimed_tokens: list = []
        try:
            with state_lock(state):
                check_request_generation(state, context="Merge datasets")
                live_pid = workspace_project_id(state, create=False)
                if raw_pid:
                    if live_pid is not None and str(live_pid) != str(raw_pid).strip():
                        raise CheckpointRefusalError(
                            "project_switched",
                            "Workspace project changed before merging datasets.",
                            status_code=409,
                            category="conflict",
                        )
                live_gen = workspace_generation(state)
                live_epoch = workspace_project_epoch(state)
                live_sig = _live_mutation_signature_locked(state)
                expected_sources = {}
                for raw_id in req.dataset_ids or ():
                    rid = resolve_dataset_id(state, raw_id)
                    if rid:
                        expected_sources[rid] = state.datasets.get(rid)
            if raw_prot:
                prot_pid = str(raw_pid).strip() if raw_pid else (str(live_pid) if live_pid else None)
                if prot_pid and valid_project_id(prot_pid):
                    pstore = CheckpointStore(prot_pid)
                    claimed_tokens = _claim_protection_tokens_for_op(
                        state,
                        op_id,
                        pstore,
                        None,
                        owner_epoch=live_epoch,
                        owner_generation=live_gen,
                        expected_mutation_sig=live_sig,
                        explicit_token=raw_prot,
                        ttl_seconds=None,
                    )
            return merge_datasets_for_request(
                state,
                req,
                expected_sources=expected_sources if raw_prot else None,
                expected_generation=live_gen,
                expected_project_epoch=live_epoch,
                expected_mutation_sig=live_sig if raw_prot else None,
            )
        finally:
            if claimed_tokens:
                _release_protection_tokens(state, claimed_tokens, op_id=op_id)
            elif raw_prot:
                try:
                    release_protection_token_for_request(state, raw_prot, project_id=raw_pid)
                except Exception:
                    pass

    try:
        return await asyncio.to_thread(_run)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.post("/api/datasets/unmerge")
async def unmerge_dataset(
    req: UnmergeDatasetsRequest,
    request: Request = None,
    state=Depends(get_state),
):
    """Split a multi-file dataset back into individual single-file datasets."""
    from fastapi.responses import JSONResponse
    from services.checkpoint_schema import CheckpointRefusalError
    from services.checkpoints import release_protection_token_for_request
    from services.workspace_generation import WorkspaceReplacedError

    raw_pid = request.headers.get("X-FiberBrowser-Project-Id") if request is not None else None
    raw_prot = request.headers.get("X-FiberBrowser-Protection-Token") if request is not None else None

    def _run():
        import secrets as _secrets
        from services.checkpoint_store import CheckpointStore, valid_project_id
        from services.checkpoints import (
            _claim_protection_tokens_for_op,
            _live_mutation_signature_locked,
            _release_protection_tokens,
        )
        from services.genome_loading import state_lock
        from services.workspace_generation import (
            check_request_generation,
            workspace_generation,
            workspace_project_epoch,
            workspace_project_id,
        )
        op_id = f"ds-unmerge:{_secrets.token_urlsafe(8)}"
        claimed_tokens: list = []
        try:
            with state_lock(state):
                check_request_generation(state, context="Unmerge dataset")
                live_pid = workspace_project_id(state, create=False)
                if raw_pid:
                    if live_pid is not None and str(live_pid) != str(raw_pid).strip():
                        raise CheckpointRefusalError(
                            "project_switched",
                            "Workspace project changed before unmerging dataset.",
                            status_code=409,
                            category="conflict",
                        )
                live_gen = workspace_generation(state)
                live_epoch = workspace_project_epoch(state)
                live_sig = _live_mutation_signature_locked(state)
                rid = resolve_dataset_id(state, req.dataset_id)
                expected_source = state.datasets.get(rid) if rid else None
            if raw_prot:
                prot_pid = str(raw_pid).strip() if raw_pid else (str(live_pid) if live_pid else None)
                if prot_pid and valid_project_id(prot_pid):
                    pstore = CheckpointStore(prot_pid)
                    claimed_tokens = _claim_protection_tokens_for_op(
                        state,
                        op_id,
                        pstore,
                        None,
                        owner_epoch=live_epoch,
                        owner_generation=live_gen,
                        expected_mutation_sig=live_sig,
                        explicit_token=raw_prot,
                        ttl_seconds=None,
                    )
            return unmerge_dataset_for_request(
                state,
                req,
                expected_source=expected_source if raw_prot else None,
                expected_generation=live_gen,
                expected_project_epoch=live_epoch,
                expected_mutation_sig=live_sig if raw_prot else None,
            )
        finally:
            if claimed_tokens:
                _release_protection_tokens(state, claimed_tokens, op_id=op_id)
            elif raw_prot:
                try:
                    release_protection_token_for_request(state, raw_prot, project_id=raw_pid)
                except Exception:
                    pass

    try:
        return await asyncio.to_thread(_run)
    except WorkspaceReplacedError as exc:
        return JSONResponse(status_code=409, content=exc.to_response_body())
    except CheckpointRefusalError as exc:
        return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.post("/api/datasets/pop_out_clusters")
async def pop_out_clusters(
    req: PopOutClustersRequest,
    state=Depends(get_state),
    jupyter_state=Depends(get_jupyter_state),
):
    """Pop one or more clusters out as first-class read-restricted native BAM datasets."""
    from services.cluster_popout import pop_out_clusters_for_request
    from services.read_pools import ReadPoolError
    try:
        return await asyncio.to_thread(pop_out_clusters_for_request, state, req, jupyter_state=jupyter_state)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/api/datasets/{dataset_id}/read_pool")
async def get_dataset_read_pool(
    dataset_id: str,
    include_members: bool = Query(False),
    state=Depends(get_state),
):
    """Inspect provenance, counts, digest, and optional canonical members of a pop-out dataset."""
    from services.cluster_popout import get_read_pool_payload
    from services.read_pools import ReadPoolError
    try:
        return await asyncio.to_thread(get_read_pool_payload, state, dataset_id, include_members=include_members)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/datasets/{dataset_id}/read_pool/refresh")
async def refresh_dataset_read_pool(
    dataset_id: str,
    req: RefreshReadPoolRequest,
    state=Depends(get_state),
    jupyter_state=Depends(get_jupyter_state),
):
    """Refresh a Follow-mode cluster pop-out when panning/zooming out within the fitted region."""
    from services.cluster_popout import refresh_read_pool_for_request
    from services.read_pools import ReadPoolError
    try:
        return await asyncio.to_thread(
            refresh_read_pool_for_request,
            state,
            dataset_id,
            req,
            jupyter_state=jupyter_state,
        )
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/datasets/{dataset_id}/read_pool/freeze")
async def freeze_dataset_read_pool(
    dataset_id: str,
    state=Depends(get_state),
):
    """Freeze a Follow-mode cluster pop-out to its current molecules."""
    from services.cluster_popout import freeze_read_pool_for_request
    from services.read_pools import ReadPoolError
    try:
        return await asyncio.to_thread(freeze_read_pool_for_request, state, dataset_id)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/datasets/read_pool/restore")
async def restore_dataset_read_pool(
    req: RestoreReadPoolRequest,
    state=Depends(get_state),
):
    """Rebuild and register a closed cluster pop-out dataset (used by undo/redo)."""
    from services.cluster_popout import restore_read_pool_dataset
    from services.read_pools import ReadPoolError
    try:
        res = await asyncio.to_thread(
            restore_read_pool_dataset,
            state,
            req.model_dump(),
            verify_fingerprints=req.verify_fingerprints,
        )
        return {"success": True, "dataset": res["dataset"]}
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/files/upload")
def upload_file_general(file: UploadFile = File(...)):
    """Upload any file and return the saved path. Used for browser drag-and-drop."""
    from services.upload_store import upload_dir
    return upload_general_file_for_request(file, upload_dir())


@router.post("/api/datasets/drop_window")
async def open_drop_window(state=Depends(get_state)):
    """
    Open a native drag-drop window that can receive files with full path access.
    Uses tkinterdnd2 for drag-drop support, with file browser fallback.
    """
    return launch_drop_window_for_state(state)


@router.get("/api/s3/status")
async def s3_status():
    """Get S3 configuration status."""
    return get_s3_status_payload()


@router.post("/api/s3/configure")
async def configure_s3(
    profile: Optional[str] = Query(None, description="AWS profile name"),
    region: Optional[str] = Query(None, description="AWS region"),
    endpoint_url: Optional[str] = Query(None, description="Custom S3 endpoint URL (Cloudflare R2, MinIO, DigitalOcean Spaces, etc.). Omit for AWS S3."),
):
    """
    Configure S3 credentials + (optional) custom S3-compatible endpoint.

    Credential methods (any combination works):
    1. AWS profile from ~/.aws/credentials
    2. Environment variables (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY)
    3. IAM roles (EC2/ECS/Lambda)
    4. None — the loader falls back to anonymous access for public buckets.

    For non-AWS S3 (Cloudflare R2, MinIO, ...), pass the service's
    endpoint URL. Requests will be routed there instead of AWS.
    """
    return configure_s3_for_request(profile=profile, region=region, endpoint_url=endpoint_url)


@router.get("/api/s3/test")
async def test_s3_access(url: str = Query(..., description="S3 URL to test (s3://bucket/key)")):
    """
    Test access to an S3 URL.

    Returns accessibility status and file metadata if accessible.
    """
    return test_s3_access_for_request(url)


@router.get("/api/s3/list")
async def list_s3_bucket(
    bucket: str = Query(..., description="S3 bucket name"),
    prefix: str = Query("", description="Key prefix filter"),
    max_keys: int = Query(100, description="Maximum objects to return")
):
    """
    List objects in an S3 bucket.

    Useful for browsing available datasets in a bucket.
    """
    return list_s3_bucket_for_request(bucket, prefix=prefix, max_keys=max_keys)


@router.get("/api/s3/presign")
async def get_presigned_url(
    url: str = Query(..., description="S3 URL (s3://bucket/key)"),
    expiration: int = Query(3600, description="URL expiration in seconds")
):
    """
    Generate a pre-signed URL for an S3 object.

    Pre-signed URLs allow temporary access without exposing credentials.
    Useful for BigBed files which don't support S3 natively.
    """
    return get_presigned_url_for_request(url, expiration=expiration)
