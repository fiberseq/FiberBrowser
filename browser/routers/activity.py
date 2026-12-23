"""Non-blocking endpoint exposing live server-side activity.

``GET /api/activity`` runs directly on the asyncio event loop, takes no state
lock, no BAM lock, and never hops onto a worker threadpool — so it responds
immediately (< 200 ms) even while all worker threads and file/state locks are
busy with long operations.
"""
from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from services.server_activity import activity_response_payload

router = APIRouter(tags=["activity"])


@router.get("/api/activity")
async def get_server_activity(
    request: Request,
    include_background: bool = Query(False),
):
    """Return currently running server operations without acquiring any state or BAM lock."""
    payload = activity_response_payload(request, include_background=include_background)
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})
