"""Pop-out tree API router: lineage inspection, lazy reopen, notes/renames, folders, trim/undo, save/load."""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from services.popout_tree import (
    create_folder,
    delete_folder,
    export_tree,
    get_tree_payload,
    import_tree,
    open_tree_nodes,
    redo_trim,
    set_window_name,
    trim_nodes,
    undo_trim,
    update_folder,
    update_node_metadata,
)
from services.read_pools import ReadPoolError
from state.dependencies import get_state

router = APIRouter(tags=["popout_tree"])


class OpenTreeNodesRequest(BaseModel):
    node_ids: list[str] = Field(default_factory=list)
    allow_missing: bool = True
    partial_ok: bool = False


class UpdateNodeRequest(BaseModel):
    custom_name: Optional[str] = None
    note: Optional[str] = None
    folder_id: Optional[str] = None


class CreateFolderRequest(BaseModel):
    name: str
    parent_id: Optional[str] = None


class UpdateFolderRequest(BaseModel):
    name: Optional[str] = None
    parent_id: Optional[str] = None


class WindowNameRequest(BaseModel):
    window_key: str
    name: Optional[str] = None


class TrimTreeRequest(BaseModel):
    node_ids: list[str] = Field(default_factory=list)
    mode: str = "this"
    dry_run: bool = False


class ExportTreeRequest(BaseModel):
    branch_node_id: Optional[str] = None
    include_twins: bool = True


class ImportTreeRequest(BaseModel):
    tree: dict[str, Any]
    path_mapping: Optional[dict[str, str]] = None
    merge: bool = True
    check_only: bool = False
    open_active: bool = False
    open_nodes: Optional[list[str]] = None


@router.get("/api/popout_tree")
async def get_popout_tree(
    include_members: bool = Query(False),
    state=Depends(get_state),
):
    """Return the workspace's pop-out lineage tree (open, minimized, and closed nodes)."""
    try:
        return await asyncio.to_thread(get_tree_payload, state, include_members=include_members)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/popout_tree/open")
async def open_popout_tree_nodes(
    req: OpenTreeNodesRequest,
    state=Depends(get_state),
):
    """Ensure tree node(s) are open live datasets, lazily rebuilding closed private BAM caches."""
    try:
        return await asyncio.to_thread(
            open_tree_nodes,
            state,
            req.node_ids,
            allow_missing=req.allow_missing,
            partial_ok=req.partial_ok,
        )
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.patch("/api/popout_tree/nodes/{node_id}")
async def patch_popout_tree_node(
    node_id: str,
    req: UpdateNodeRequest,
    state=Depends(get_state),
):
    """Update a pop-out tree node's custom name, note, or user folder."""
    fields = req.model_fields_set
    try:
        return await asyncio.to_thread(
            update_node_metadata,
            state,
            node_id,
            custom_name=req.custom_name if "custom_name" in fields else ...,
            note=req.note if "note" in fields else ...,
            folder_id=req.folder_id if "folder_id" in fields else ...,
        )
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/popout_tree/folders")
async def post_popout_tree_folder(
    req: CreateFolderRequest,
    state=Depends(get_state),
):
    """Create a user folder in the pop-out tree."""
    try:
        return await asyncio.to_thread(create_folder, state, req.name, parent_id=req.parent_id)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.patch("/api/popout_tree/folders/{folder_id}")
async def patch_popout_tree_folder(
    folder_id: str,
    req: UpdateFolderRequest,
    state=Depends(get_state),
):
    """Rename or re-parent a user folder in the pop-out tree."""
    fields = req.model_fields_set
    try:
        return await asyncio.to_thread(
            update_folder,
            state,
            folder_id,
            name=req.name if "name" in fields else ...,
            parent_id=req.parent_id if "parent_id" in fields else ...,
        )
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.delete("/api/popout_tree/folders/{folder_id}")
async def delete_popout_tree_folder(
    folder_id: str,
    state=Depends(get_state),
):
    """Delete a user folder, leaving its nodes unfiled without removing any datasets."""
    try:
        return await asyncio.to_thread(delete_folder, state, folder_id)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.patch("/api/popout_tree/window_name")
async def patch_popout_window_name(
    req: WindowNameRequest,
    state=Depends(get_state),
):
    """Set or clear a custom user label for a fitted genomic window group."""
    try:
        return await asyncio.to_thread(set_window_name, state, req.window_key, req.name)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/popout_tree/trim")
async def trim_popout_tree(
    req: TrimTreeRequest,
    state=Depends(get_state),
):
    """Explicitly trim pop-out node(s) ('this' re-parents children; 'branch' trims descendants)."""
    try:
        return await asyncio.to_thread(
            trim_nodes,
            state,
            req.node_ids,
            mode=req.mode,
            dry_run=req.dry_run,
        )
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/popout_tree/undo")
async def undo_popout_tree_trim(state=Depends(get_state)):
    """Undo the last pop-out tree trim operation."""
    try:
        return await asyncio.to_thread(undo_trim, state)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/popout_tree/redo")
async def redo_popout_tree_trim(state=Depends(get_state)):
    """Redo a previously undone pop-out tree trim operation."""
    try:
        return await asyncio.to_thread(redo_trim, state)
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/popout_tree/export")
async def export_popout_tree(
    req: ExportTreeRequest,
    state=Depends(get_state),
):
    """Export the whole pop-out tree or a single branch as portable JSON (read-ID lists only)."""
    try:
        return await asyncio.to_thread(
            export_tree,
            state,
            branch_node_id=req.branch_node_id,
            include_twins=req.include_twins,
        )
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.post("/api/popout_tree/import")
async def import_popout_tree(
    req: ImportTreeRequest,
    state=Depends(get_state),
):
    """Load a standalone pop-out tree JSON, checking source BAMs for missing saved read IDs."""
    try:
        return await asyncio.to_thread(
            import_tree,
            state,
            req.tree,
            path_mapping=req.path_mapping,
            merge=req.merge,
            check_only=req.check_only,
            open_active=req.open_active,
            open_nodes=req.open_nodes,
        )
    except ReadPoolError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
