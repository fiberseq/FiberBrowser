"""Checkpoint Phase 1 + Phase 2 HTTP API and workspace revision/hydration endpoints."""
from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, StrictInt

from services.checkpoint_schema import CheckpointRefusalError
from services.checkpoints import (
    acknowledge_browser_capture,
    acknowledge_browser_restore,
    branch_checkpoint,
    check_checkpoint_files,
    clear_recovery_snapshot,
    compare_checkpoints,
    create_checkpoint,
    delete_checkpoint,
    get_checkpoint,
    get_checkpoint_op_status,
    get_checkpoint_read_scope,
    get_checkpoint_settings,
    get_checkpoint_thumbnail,
    get_checkpoint_thumbnail_with_ref,
    get_recovery_status,
    get_workspace_hydration,
    get_workspace_revision,
    list_checkpoints,
    list_persisted_projects,
    open_project,
    prepare_checkpoint_restore,
    release_protection_token_for_request,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint,
    update_checkpoint_settings,
)
from services.workspace_generation import (
    WORKSPACE_GENERATION_HEADER,
    WorkspaceReplacedError,
    parse_generation_header,
)
from state.dependencies import get_dafc_state, get_state

router = APIRouter(tags=["checkpoints"])


class CheckpointCreateRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    kind: str = "manual"
    reason: Optional[str] = None
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    frontend_state: Optional[Dict[str, Any]] = None
    panel_read_scopes: Optional[Dict[str, Any]] = None
    thumbnail_data_url: Optional[str] = None
    deduplicate: bool = False
    protect_checkpoint_id: Optional[str] = None
    expected_generation: Optional[StrictInt] = None
    expected_project_id: Optional[str] = None
    reference_claim: Optional[Dict[str, Any]] = None
    require_displayed_scope: bool = False
    wait_for_browser: bool = False
    browser_timeout: float = 30.0
    window_id: Optional[str] = None
    idempotency_key: Optional[str] = None


class CheckpointUpdateRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    pinned: Optional[bool] = None
    expected_project_id: Optional[str] = None


class CheckpointBranchRequest(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    path_mapping: Optional[Dict[str, str]] = None
    expected_generation: Optional[StrictInt] = None
    expected_project_id: Optional[str] = None
    protection_token: Optional[str] = None
    idempotency_key: Optional[str] = None
    wait_for_browser: bool = False
    browser_timeout: float = 30.0


class CheckpointSettingsUpdateRequest(BaseModel):
    max_manual_checkpoints: Optional[int] = None
    max_auto_checkpoints: Optional[int] = None
    auto_retention_days: Optional[int] = None
    max_project_bytes: Optional[int] = None
    expected_project_id: Optional[str] = None


class CheckpointFileCheckRequest(BaseModel):
    mapping: Optional[Dict[str, str]] = None
    anchor: Optional[Dict[str, str]] = None
    search_root: Optional[str] = None


class CheckpointPrepareRequest(BaseModel):
    path_mapping: Optional[Dict[str, str]] = None
    expected_generation: Optional[StrictInt] = None
    expected_project_id: Optional[str] = None
    protection_token: Optional[str] = None


class CheckpointRestoreRequest(BaseModel):
    path_mapping: Optional[Dict[str, str]] = None
    expected_generation: Optional[StrictInt] = None
    expected_project_id: Optional[str] = None
    prepare_id: Optional[str] = None
    protection_token: Optional[str] = None
    idempotency_key: Optional[str] = None
    wait_for_browser: bool = False
    browser_timeout: float = 30.0


class RecoverySaveRequest(BaseModel):
    chrom: Optional[str] = None
    start: Optional[int] = None
    end: Optional[int] = None
    frontend_state: Optional[Dict[str, Any]] = None
    panel_read_scopes: Optional[Dict[str, Any]] = None
    thumbnail_data_url: Optional[str] = None
    expected_generation: Optional[StrictInt] = None
    expected_project_id: Optional[str] = None
    expected_digest: Optional[str] = None
    expected_updated_at: Optional[str] = None
    expected_absent: bool = False
    reference_claim: Optional[Dict[str, Any]] = None


class RecoveryRestoreRequest(BaseModel):
    project_id: Optional[str] = None
    expected_project_id: Optional[str] = None
    path_mapping: Optional[Dict[str, str]] = None
    expected_generation: Optional[StrictInt] = None
    expected_digest: Optional[str] = None
    expected_updated_at: Optional[str] = None
    protection_token: Optional[str] = None
    require_empty_workspace: bool = False
    wait_for_browser: bool = False
    browser_timeout: float = 30.0


class BrowserCaptureAckRequest(BaseModel):
    op_id: str
    workspace_generation: Optional[StrictInt] = None
    viewport: Optional[Dict[str, Any]] = None
    frontend_state: Optional[Dict[str, Any]] = None
    panel_read_scopes: Optional[Dict[str, Any]] = None
    reference_claim: Optional[Dict[str, Any]] = None
    window_id: Optional[str] = None
    error: Optional[Any] = None


class BrowserRestoreAckRequest(BaseModel):
    op_id: Optional[str] = None
    workspace_generation: Optional[StrictInt] = None
    verification: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


class ReleaseProtectionRequest(BaseModel):
    protection_token: str
    project_id: Optional[str] = None


PROJECT_ID_HEADER = "X-FiberBrowser-Project-Id"


def _expected_generation(request: Optional[Request], body_gen: Optional[int]) -> Optional[int]:
    if body_gen is not None:
        return int(body_gen)
    if request is None:
        return None
    try:
        return parse_generation_header(request.headers.get(WORKSPACE_GENERATION_HEADER))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _expected_project_id(request: Optional[Request], explicit: Optional[str] = None) -> Optional[str]:
    if explicit:
        return str(explicit).strip() or None
    if request is None:
        return None
    raw = request.headers.get(PROJECT_ID_HEADER)
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def _refusal_response(exc: CheckpointRefusalError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


def _replaced_response(exc: WorkspaceReplacedError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.to_response_body())


@router.get("/api/checkpoints")
async def list_checkpoints_route(request: Request = None, state=Depends(get_state)):
    try:
        return await asyncio.to_thread(list_checkpoints, state, request=request)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints")
async def create_checkpoint_route(
    req: CheckpointCreateRequest,
    request: Request = None,
    state=Depends(get_state),
    dafc_state=Depends(get_dafc_state),
):
    from services.server_activity import track_activity
    expected_gen = _expected_generation(request, req.expected_generation)
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        def _run():
            with track_activity("export", "Saving checkpoint…", state=state, phase="capturing workspace"):
                return create_checkpoint(
                    state,
                    name=req.name,
                    description=req.description,
                    kind=req.kind,
                    reason=req.reason,
                    chrom=req.chrom,
                    start=req.start,
                    end=req.end,
                    frontend_state=req.frontend_state,
                    panel_read_scopes=req.panel_read_scopes,
                    thumbnail_data_url=req.thumbnail_data_url,
                    deduplicate=req.deduplicate,
                    protect_checkpoint_id=req.protect_checkpoint_id,
                    expected_generation=expected_gen,
                    expected_project_id=expected_pid,
                    reference_claim=req.reference_claim,
                    require_displayed_scope=req.require_displayed_scope,
                    wait_for_browser=req.wait_for_browser,
                    browser_timeout=req.browser_timeout,
                    window_id=req.window_id,
                    idempotency_key=req.idempotency_key,
                    request=request,
                    dafc_state=dafc_state,
                )
        return await asyncio.to_thread(_run)
    except HTTPException:
        raise
    except WorkspaceReplacedError as exc:
        return _replaced_response(exc)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/checkpoints/compare")
async def compare_checkpoints_route(
    left: str = Query(...),
    right: str = Query(...),
    project_id: Optional[str] = Query(None),
    request: Request = None,
    state=Depends(get_state),
):
    expected_pid = _expected_project_id(request, project_id)
    try:
        return await asyncio.to_thread(
            compare_checkpoints, state, left, right, expected_project_id=expected_pid, request=request,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {exc.args[0] if exc.args else ''}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/checkpoints/settings")
async def get_checkpoint_settings_route(request: Request = None, state=Depends(get_state)):
    try:
        return await asyncio.to_thread(get_checkpoint_settings, state, request=request)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.patch("/api/checkpoints/settings")
async def update_checkpoint_settings_route(
    req: CheckpointSettingsUpdateRequest,
    request: Request = None,
    state=Depends(get_state),
):
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        return await asyncio.to_thread(
            update_checkpoint_settings,
            state,
            max_manual_checkpoints=req.max_manual_checkpoints,
            max_auto_checkpoints=req.max_auto_checkpoints,
            auto_retention_days=req.auto_retention_days,
            max_project_bytes=req.max_project_bytes,
            expected_project_id=expected_pid,
            request=request,
        )
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/checkpoints/recovery")
async def get_recovery_status_route(request: Request = None, state=Depends(get_state)):
    try:
        return await asyncio.to_thread(get_recovery_status, state, request=request)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/recovery")
async def save_recovery_snapshot_route(
    req: RecoverySaveRequest,
    request: Request = None,
    state=Depends(get_state),
    dafc_state=Depends(get_dafc_state),
):
    expected_gen = _expected_generation(request, req.expected_generation)
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        return await asyncio.to_thread(
            save_recovery_snapshot,
            state,
            chrom=req.chrom,
            start=req.start,
            end=req.end,
            frontend_state=req.frontend_state,
            panel_read_scopes=req.panel_read_scopes,
            thumbnail_data_url=req.thumbnail_data_url,
            expected_generation=expected_gen,
            expected_project_id=expected_pid,
            expected_digest=req.expected_digest,
            expected_updated_at=req.expected_updated_at,
            expected_absent=req.expected_absent,
            reference_claim=req.reference_claim,
            request=request,
            dafc_state=dafc_state,
        )
    except HTTPException:
        raise
    except WorkspaceReplacedError as exc:
        return _replaced_response(exc)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/recovery/restore")
async def restore_recovery_snapshot_route(
    req: RecoveryRestoreRequest,
    request: Request = None,
    state=Depends(get_state),
    dafc_state=Depends(get_dafc_state),
):
    from services.server_activity import track_activity
    expected_gen = _expected_generation(request, req.expected_generation)
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        def _run():
            with track_activity("export", "Recovering workspace…", state=state, phase="staging recovery"):
                return restore_recovery_snapshot(
                    state,
                    project_id=req.project_id,
                    expected_project_id=expected_pid,
                    path_mapping=req.path_mapping,
                    expected_generation=expected_gen,
                    expected_digest=req.expected_digest,
                    expected_updated_at=req.expected_updated_at,
                    protection_token=req.protection_token,
                    require_empty_workspace=bool(req.require_empty_workspace),
                    wait_for_browser=req.wait_for_browser,
                    browser_timeout=req.browser_timeout,
                    request=request,
                    dafc_state=dafc_state,
                )
        return await asyncio.to_thread(_run)
    except KeyError:
        raise HTTPException(status_code=404, detail="No recovery snapshot found")
    except WorkspaceReplacedError as exc:
        return _replaced_response(exc)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.delete("/api/checkpoints/recovery")
async def clear_recovery_snapshot_route(
    project_id: Optional[str] = Query(None),
    expected_digest: Optional[str] = Query(None),
    expected_updated_at: Optional[str] = Query(None),
    request: Request = None,
    state=Depends(get_state),
):
    try:
        return await asyncio.to_thread(
            clear_recovery_snapshot,
            state,
            project_id=project_id,
            expected_digest=expected_digest,
            expected_updated_at=expected_updated_at,
            request=request,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/checkpoints/projects")
async def list_projects_route(request: Request = None, state=Depends(get_state)):
    try:
        return await asyncio.to_thread(list_persisted_projects, state, request=request)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/projects/{project_id}/open")
async def open_project_route(project_id: str, request: Request = None, state=Depends(get_state)):
    try:
        return await asyncio.to_thread(open_project, state, project_id, request=request)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Project not found: {project_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/checkpoints/ops/{op_id}")
async def checkpoint_op_status_route(op_id: str, request: Request = None, state=Depends(get_state)):
    from services.checkpoint_schema import check_lab_session_identity
    try:
        check_lab_session_identity(request)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)
    return get_checkpoint_op_status(state, op_id)


@router.post("/api/checkpoints/browser/capture_ack")
async def browser_capture_ack_route(req: BrowserCaptureAckRequest, request: Request = None, state=Depends(get_state)):
    from services.checkpoint_schema import check_lab_session_identity
    try:
        check_lab_session_identity(request)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)
    has_error = req.error is not None
    payload = None if has_error else {
        "workspace_generation": req.workspace_generation,
        "viewport": req.viewport,
        "frontend_state": req.frontend_state,
        "panel_read_scopes": req.panel_read_scopes,
        "reference_claim": req.reference_claim,
        "window_id": req.window_id,
    }
    res = acknowledge_browser_capture(
        state,
        op_id=req.op_id,
        payload=payload,
        error=req.error,
        has_error=has_error,
        window_id=req.window_id,
    )
    status_code = res.pop("status_code", None) if isinstance(res, dict) else None
    if isinstance(status_code, int) and status_code >= 400:
        return JSONResponse(status_code=status_code, content=res)
    return res


@router.post("/api/checkpoints/browser/restore_ack")
async def browser_restore_ack_route(req: BrowserRestoreAckRequest, request: Request = None, state=Depends(get_state)):
    from services.checkpoint_schema import check_lab_session_identity
    try:
        check_lab_session_identity(request)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)
    res = await asyncio.to_thread(
        acknowledge_browser_restore,
        state,
        op_id=req.op_id,
        workspace_gen=req.workspace_generation,
        verification=req.verification,
        error=req.error,
    )
    status_code = res.pop("status_code", None) if isinstance(res, dict) else None
    if isinstance(status_code, int) and status_code >= 400:
        return JSONResponse(status_code=status_code, content=res)
    return res


@router.get("/api/checkpoints/{checkpoint_id}")
async def get_checkpoint_route(checkpoint_id: str, request: Request = None, state=Depends(get_state)):
    expected_pid = _expected_project_id(request)
    try:
        return await asyncio.to_thread(
            get_checkpoint, state, checkpoint_id, expected_project_id=expected_pid, request=request,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.patch("/api/checkpoints/{checkpoint_id}")
async def update_checkpoint_route(
    checkpoint_id: str,
    req: CheckpointUpdateRequest,
    request: Request = None,
    state=Depends(get_state),
):
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        return await asyncio.to_thread(
            update_checkpoint,
            state,
            checkpoint_id,
            name=req.name,
            description=req.description,
            description_set="description" in req.model_fields_set,
            pinned=req.pinned,
            expected_project_id=expected_pid,
            request=request,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.delete("/api/checkpoints/{checkpoint_id}")
async def delete_checkpoint_route(
    checkpoint_id: str,
    project_id: Optional[str] = Query(None),
    request: Request = None,
    state=Depends(get_state),
):
    expected_pid = _expected_project_id(request, project_id)
    try:
        return await asyncio.to_thread(
            delete_checkpoint, state, checkpoint_id, expected_project_id=expected_pid, request=request,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/checkpoints/{checkpoint_id}/thumbnail")
async def get_checkpoint_thumbnail_route(
    checkpoint_id: str,
    v: Optional[str] = Query(None),
    project_id: Optional[str] = Query(None),
    request: Request = None,
    state=Depends(get_state),
):
    from services.runtime import get_lab_mode
    expected_pid = _expected_project_id(request, project_id)
    try:
        thumb = await asyncio.to_thread(
            get_checkpoint_thumbnail_with_ref,
            state,
            checkpoint_id,
            expected_project_id=expected_pid,
            request=request,
        )
        if thumb is None:
            raise HTTPException(status_code=404, detail="Checkpoint has no thumbnail")
        raw, mime, tref = thumb
        # Never serve a different thumbnail image when the caller requested a specific version ref!
        if v is not None and str(v) != str(tref or ""):
            raise CheckpointRefusalError(
                "thumbnail_version_mismatch",
                "Requested thumbnail version does not match the current checkpoint.",
                status_code=409,
                category="conflict",
            )
        if get_lab_mode():
            cache_header = "private, no-store"
        elif v and tref and str(v) == str(tref):
            cache_header = "private, max-age=3600, immutable"
        else:
            cache_header = "private, no-store"
        return Response(
            content=raw,
            media_type=mime,
            headers={"Cache-Control": cache_header, "X-Content-Type-Options": "nosniff"},
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/{checkpoint_id}/check_files")
async def check_checkpoint_files_route(
    checkpoint_id: str,
    req: CheckpointFileCheckRequest,
    request: Request = None,
    state=Depends(get_state),
):
    expected_pid = _expected_project_id(request)
    try:
        return await asyncio.to_thread(
            check_checkpoint_files,
            state,
            checkpoint_id,
            mapping=req.mapping,
            anchor=req.anchor,
            search_root=req.search_root,
            expected_project_id=expected_pid,
            request=request,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/checkpoints/{checkpoint_id}/read_scope")
async def get_checkpoint_read_scope_route(
    checkpoint_id: str,
    panel_id: Optional[str] = Query(None),
    request: Request = None,
    state=Depends(get_state),
):
    expected_pid = _expected_project_id(request)
    try:
        return await asyncio.to_thread(
            get_checkpoint_read_scope,
            state,
            checkpoint_id,
            panel_id=panel_id,
            expected_project_id=expected_pid,
            request=request,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Not found: {exc.args[0] if exc.args else checkpoint_id}")
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/{checkpoint_id}/prepare")
async def prepare_checkpoint_restore_route(
    checkpoint_id: str,
    req: CheckpointPrepareRequest,
    request: Request = None,
    state=Depends(get_state),
    dafc_state=Depends(get_dafc_state),
):
    expected_gen = _expected_generation(request, req.expected_generation)
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        return await asyncio.to_thread(
            prepare_checkpoint_restore,
            state,
            checkpoint_id,
            path_mapping=req.path_mapping,
            expected_generation=expected_gen,
            expected_project_id=expected_pid,
            protection_token=req.protection_token,
            request=request,
            dafc_state=dafc_state,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except WorkspaceReplacedError as exc:
        return _replaced_response(exc)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/{checkpoint_id}/restore")
async def restore_checkpoint_route(
    checkpoint_id: str,
    req: CheckpointRestoreRequest,
    request: Request = None,
    state=Depends(get_state),
    dafc_state=Depends(get_dafc_state),
):
    from services.server_activity import track_activity
    expected_gen = _expected_generation(request, req.expected_generation)
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        def _run():
            with track_activity("export", "Restoring checkpoint…", state=state, phase="staging restore"):
                return restore_checkpoint(
                    state,
                    checkpoint_id,
                    path_mapping=req.path_mapping,
                    expected_generation=expected_gen,
                    expected_project_id=expected_pid,
                    prepare_id=req.prepare_id,
                    protection_token=req.protection_token,
                    idempotency_key=req.idempotency_key,
                    wait_for_browser=req.wait_for_browser,
                    browser_timeout=req.browser_timeout,
                    request=request,
                    dafc_state=dafc_state,
                )
        return await asyncio.to_thread(_run)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except WorkspaceReplacedError as exc:
        return _replaced_response(exc)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/{checkpoint_id}/branch")
async def branch_checkpoint_route(
    checkpoint_id: str,
    req: CheckpointBranchRequest,
    request: Request = None,
    state=Depends(get_state),
    dafc_state=Depends(get_dafc_state),
):
    from services.server_activity import track_activity
    expected_gen = _expected_generation(request, req.expected_generation)
    expected_pid = _expected_project_id(request, req.expected_project_id)
    try:
        def _run():
            with track_activity("export", "Branching checkpoint…", state=state, phase="staging branch"):
                return branch_checkpoint(
                    state,
                    checkpoint_id,
                    name=req.name,
                    description=req.description,
                    path_mapping=req.path_mapping,
                    expected_generation=expected_gen,
                    expected_project_id=expected_pid,
                    protection_token=req.protection_token,
                    idempotency_key=req.idempotency_key,
                    wait_for_browser=req.wait_for_browser,
                    browser_timeout=req.browser_timeout,
                    request=request,
                    dafc_state=dafc_state,
                )
        return await asyncio.to_thread(_run)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Checkpoint not found: {checkpoint_id}")
    except WorkspaceReplacedError as exc:
        return _replaced_response(exc)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.post("/api/checkpoints/release-protection")
async def release_protection_route(
    req: ReleaseProtectionRequest,
    request: Request = None,
    state=Depends(get_state),
):
    expected_pid = _expected_project_id(request, req.project_id)
    try:
        return await asyncio.to_thread(
            release_protection_token_for_request,
            state,
            req.protection_token,
            project_id=expected_pid,
            request=request,
        )
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/workspace/revision")
async def workspace_revision_route(request: Request = None, state=Depends(get_state)):
    from services.checkpoint_schema import check_lab_session_identity
    try:
        check_lab_session_identity(request)
        return await asyncio.to_thread(get_workspace_revision, state)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)


@router.get("/api/workspace/hydration")
async def workspace_hydration_route(request: Request = None, state=Depends(get_state)):
    from services.checkpoint_schema import check_lab_session_identity
    try:
        check_lab_session_identity(request)
        return await asyncio.to_thread(get_workspace_hydration, state)
    except CheckpointRefusalError as exc:
        return _refusal_response(exc)
