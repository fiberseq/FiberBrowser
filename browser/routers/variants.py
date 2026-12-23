"""SNPs and SNP combinations in a view (the Variants panel)."""
from __future__ import annotations

import asyncio
import threading

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from services.variants_endpoint import VariantsCancelled, VariantsRequestError, alleles_payload, snps_payload
from state.dependencies import get_state
from utils.request_body import json_object_body
from utils.responses import ORJSONResponse

router = APIRouter(tags=["reads"])


async def _run(request: Request, fn, state, body: dict):
    """``fn`` in a worker thread, cancelled when the client goes away (a new view, Cancel, a closed tab)."""
    gone = threading.Event()

    async def _watch():
        from services.client_disconnect import wait_for_disconnect
        try:
            await wait_for_disconnect(request)
        except Exception:
            return
        gone.set()

    watcher = asyncio.create_task(_watch())
    from services.background_work import cancel_scope, Cancelled
    from services.reconstruction_budget import ResourceResult
    def compute():
        # A body Min footprints is the whole request's: the SV selection and classification (sv_evidence
        # call_rule_keeps reads the request threshold) use the threshold the SNP scan does (Codex 321 r1 #11).
        # With the uncalled rule as one setting: a body threshold >= 0 hides uncalled reads unless the body itself
        # says otherwise (an outer "All reads" query must not keep threshold 0 for the SV paths; Codex 321 r2 #10).
        from contextlib import ExitStack
        from services.signal_evidence import hide_uncalled_for_request, min_footprints_for_request, parse_min_footprints
        given = parse_min_footprints(body.get("min_footprints")) if isinstance(body, dict) else None
        with cancel_scope(gone), ExitStack() as scope:
            if given is not None:
                scope.enter_context(min_footprints_for_request(given))
                if given >= 0 and body.get("hide_uncalled") is None:
                    scope.enter_context(hide_uncalled_for_request(True))
            return fn(state, body, gone.is_set)
    try:
        payload = await asyncio.to_thread(compute)
    except VariantsRequestError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    except (VariantsCancelled, Cancelled):
        return JSONResponse({"detail": "cancelled"}, status_code=499)
    except ResourceResult as exc:
        return ORJSONResponse({**exc.payload(), 'detail': f'{exc.status}: {exc.reason}'}, status_code=413)
    finally:
        gone.set()
        watcher.cancel()
    return ORJSONResponse(payload)


@router.post("/api/variants/snps")
async def post_variant_snps(request: Request, state=Depends(get_state)):
    """SNPs (and small indels) in a view: allele counts, minor-allele fraction, strands, DAF-safe calls."""
    body = await json_object_body(request)
    return await _run(request, snps_payload, state, body)


@router.post("/api/variants/alleles")
async def post_variant_alleles(request: Request, state=Depends(get_state)):
    """The view's reads grouped by allele at one SNP, by allele combination at several, or by HP tag."""
    body = await json_object_body(request)
    return await _run(request, alleles_payload, state, body)


@router.post("/api/variants/svs")
async def post_variant_svs(request: Request, state=Depends(get_state)):
    """SV clusters (deletions and insertions) in a view."""
    from services.variants_endpoint import svs_payload
    body = await json_object_body(request)
    return await _run(request, svs_payload, state, body)


@router.post("/api/variants/sv_linkage")
async def post_variant_sv_linkage(request: Request, state=Depends(get_state)):
    """An SV's carriers vs reference reads at each SNP of the view (which alleles travel with it)."""
    from services.variants_endpoint import sv_linkage_payload
    body = await json_object_body(request)
    return await _run(request, sv_linkage_payload, state, body)


async def _facade(request: Request, fn, state, body: dict, error_type):
    """An async façade (it may await the graph helper), refused with its status and code."""
    from services.background_work import Cancelled
    from services.reconstruction_budget import ResourceResult
    from services.variant_carriers import CarrierFacadeError
    try:
        payload = await fn(state, body)
    # (a carrier refusal raised inside Genotype's or Compare's graph prefetch keeps its status and code, G3 #18)
    except (error_type, CarrierFacadeError) as exc:
        return JSONResponse({"detail": str(exc), "code": getattr(exc, "code", None)}, status_code=exc.status)
    except Cancelled:
        return JSONResponse({"detail": "cancelled"}, status_code=499)
    except ResourceResult as exc:
        return ORJSONResponse({**exc.payload(), 'detail': f'{exc.status}: {exc.reason}'}, status_code=413)
    return ORJSONResponse(payload)


@router.post("/api/variants/carriers")
async def post_variant_carriers(request: Request, state=Depends(get_state)):
    """One variant's carriers in one response shape and status vocabulary, from its source's rule (native SV evidence
    tiers, live-lift difference alleles or graph path carriage), under the shared evidence policy
    (services/variant_carriers.py). Lifted and graph sources are the host's: refused on public servers and for
    remote viewers."""
    from services.variant_carriers import CarrierFacadeError, carriers
    body = await json_object_body(request)
    return await _facade(request, carriers, state, body, CarrierFacadeError)


@router.post("/api/variants/find")
async def post_variant_find(request: Request, state=Depends(get_state)):
    """The view's variants merged by variantKey across SV rows, cached SNP scans, live-lift differences and graph
    insertions, with a cell per dataset (counts, or why there are none) (services/variant_find.py)."""
    from services.variant_find import FindError, find
    body = await json_object_body(request)
    return await _facade(request, find, state, body, FindError)


@router.post("/api/variants/genotype")
async def post_variant_genotype(request: Request, state=Depends(get_state)):
    """Genotype groups: the reads of each pooled dataset grouped by their genotype at the selected variants (SNPs, SVs,
    lift differences, graph variants), by informative SNPs, HP tag or haplotype, under the shared evidence policy
    (services/variant_genotype.py: /api/variants/alleles for SNPs and native SVs, the hub's per-read states for the
    rest). Lifted and graph refs read the host's maps and packages: refused on public servers and for remote viewers."""
    from services.variant_genotype import GenotypeError, genotype
    body = await json_object_body(request)
    return await _facade(request, genotype, state, body, GenotypeError)


@router.post("/api/variants/quantify")
async def post_variant_quantify(request: Request, state=Depends(get_state)):
    """Compare (Variants › Compare): carriers vs non-carriers of a native SV or a lift difference as window-quant units
    and groups (junction, flanks, and the interior on the alt-allele axis of an insertion), for the browser's engine and
    its Python twin (``compute``) (services/variant_quant.py). Graph insertions stay on /api/graph/quantify; graph
    deletions and replacements are refused. Lift differences read the host's maps: refused on public servers and for
    remote viewers."""
    from services.variant_quant import QuantError, quantify
    body = await json_object_body(request)
    return await _facade(request, quantify, state, body, QuantError)
