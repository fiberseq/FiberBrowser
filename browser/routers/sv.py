"""Structural-variant endpoints: allele split and inserted sequence (fb-n9-sv)."""
from __future__ import annotations

import asyncio
from typing import Optional
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from services.sv_endpoint import SvRequestError, sv_insert_seq_payload, sv_split_payload
from state.dependencies import get_state
from utils.request_body import json_object_body
from utils.responses import ORJSONResponse

router = APIRouter(tags=["reads"])


def _int(body: dict, key: str, default=None):
    value = body.get(key, default)
    if value is None:
        raise SvRequestError(f"missing {key}")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise SvRequestError(f"{key} must be an integer") from None


@router.post("/api/sv/split")
async def post_sv_split(request: Request, state=Depends(get_state)):
    """Classify every read in a region by one SV: carrier, reference or not informative."""
    body = await json_object_body(request)
    from services.background_work import Cancelled, cancelled_response, run_background
    from services.signal_evidence import body_hide_uncalled, request_spanning
    from services import fiberhmm_variant_layers as fvl
    from services.reconstruction_budget import ResourceResult
    # Geometry scans and diagnostic DP both stop when the client goes away.
    # Requests share completed extraction, never policy-specific calls.
    async def compute(function, *args, **kwargs):
        if body.get('allele_target') is not None:
            return await run_background(request, ('sv-allele-enrichment', id(body)), function, *args, **kwargs)
        return await run_background(request, ('sv-geometry-scan', id(body)), function, *args, wait_for_reads=False, **kwargs)
    # The displayed cohort: the panel's read subset, its reads hidden with Hide read, and its DAF strand are the only
    # reads classified and counted (Codex audit 63 G5 guard; the engine reads the scope from the state).
    read_ids, hidden = body.get("read_ids"), body.get("hidden_read_ids")
    for key, ids in (("read_ids", read_ids), ("hidden_read_ids", hidden)):
        if ids is not None and (not isinstance(ids, list) or not all(isinstance(x, str) for x in ids)):
            return JSONResponse({"detail": f"{key} must be a list of read names"}, status_code=400)
    from services.read_strand import normalize_strand
    try:
        strand = normalize_strand(body.get("strand"))
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    from services.variants_endpoint import VariantsRequestError, _scoped_state
    scope_keys = ("read_ids", "exact_read_ids", "exclude_read_ids", "filter_groups", "exclude_filter_groups", "union_scopes")
    if any(body.get(k) is not None for k in scope_keys) or hidden or strand:
        try:
            state = _scoped_state(state, body)
        except VariantsRequestError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    try:
        start_i, end_i = _int(body, "start"), _int(body, "end")
        view = fvl.body_spanning_view(body, start_i, end_i)
        payload = await compute(
            sv_split_payload, state,
            dataset_id=str(body.get("dataset_id") or ""),
            chrom=str(body.get("chrom") or ""),
            start=start_i, end=end_i,
            t=str(body.get("t") or ""), ref=_int(body, "ref"), length=_int(body, "len"),
            margin=body.get("margin"),
            include_duplicates=bool(body.get("include_duplicates", False)), include_qcfail=bool(body.get("include_qcfail", False)),
            include_putative=bool(body.get("include_putative", True)),
            include_ambiguous=bool(body.get("include_ambiguous", False)),
            include_conflicting=bool(body.get("include_conflicting", False)),
            conflict_options=body.get("conflict_options"),
            target_end=_int(body, 'ref_end') if body.get('ref_end') is not None else None,
            payload_version=_int(body, 'payload_version', 1),
            allele_target=body.get('allele_target'),
            hide_uncalled=body_hide_uncalled(body),
            # (Spanning reads only, judged on the panel's view the split was asked for, as the SV list: G6 #8)
            spanning=(view if request_spanning() else None),
            quality_window=view,
        )
    except SvRequestError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    except ResourceResult as exc:
        return ORJSONResponse({**exc.payload(), 'detail': f'{exc.status}: {exc.reason}'},
                              status_code=499 if exc.status == 'cancelled' else 413)
    except Cancelled:
        return cancelled_response()
    return ORJSONResponse(payload)


from typing import Optional


@router.get("/api/sv/insert_seq")
async def get_sv_insert_seq(
    dataset_id: str = Query(...), chrom: str = Query(...), ref: int = Query(...),
    read_id: str = Query(...), q: int = Query(...), length: int = Query(..., alias="len"),
    analysis_id: Optional[str] = Query(None),
    include_duplicates: bool = Query(False),
    include_qcfail: bool = Query(False),
    source_path: Optional[str] = Query(None),
    record_sha256: Optional[str] = Query(None),
    view_start: Optional[int] = Query(None, ge=0),
    view_end: Optional[int] = Query(None, ge=0),
    state=Depends(get_state),
):
    """The inserted bases of one read's insertion (SEQ frame)."""
    view = (view_start, view_end) if view_start is not None and view_end is not None and view_end > view_start else None
    try:
        payload = await asyncio.to_thread(
            sv_insert_seq_payload, state, dataset_id=dataset_id, chrom=chrom, ref=ref,
            read_id=read_id, q=q, length=length, analysis_id=analysis_id,
            include_duplicates=include_duplicates, include_qcfail=include_qcfail,
            source_path=source_path, record_sha256=record_sha256, view=view)
    except SvRequestError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    return ORJSONResponse(payload)
