"""Live-lift endpoints (DESIGN_LIVE_LIFT.md §3.1): open a lifted dataset,
inspect a graphlift map, change a lifted dataset's settings. Every route
answers 404 when live lift is off (``FIBERBROWSER_LIVE_LIFT=0``, or a lab/public server)."""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from state.dependencies import get_state

router = APIRouter(tags=["live lift"])


class LiftDatasetRequest(BaseModel):
    paths: list[str] = Field(default_factory=list, description="Source BAM file(s), aligned to the source assembly")
    manifest: str = Field(..., description="The graphlift sidecar manifest (.graphlift.json)")
    haplotypes: list[str] = Field(default_factory=list, description="Haplotype keys or labels (MAT/PAT); empty: all")
    settings: Optional[dict] = None
    label: Optional[str] = None
    source_fasta: Optional[str] = Field(None, description="Source assembly FASTA for anchor sequence spot checks")


class LiftSettingsRequest(BaseModel):
    settings: Optional[dict] = None
    haplotypes: Optional[list[str]] = None


@router.get("/api/lift/enabled")
async def lift_enabled():
    from services.lift.dataset import live_lift_enabled
    return {"enabled": live_lift_enabled()}


@router.get("/api/lift/inspect")
async def lift_inspect(manifest: str = Query(..., description="graphlift sidecar manifest")):
    from services.lift.registration import inspect_map
    try:
        return await asyncio.to_thread(inspect_map, manifest)
    except (OSError, ValueError) as exc:
        return {"success": False, "error": f"Cannot read the map: {exc}"}


@router.get("/api/lift/maps")
async def lift_map_suggestions(near: str = Query("", description="a BAM whose neighbourhood to search"), state=Depends(get_state)):
    """Lift maps a BAM could be viewed through, with whether its contigs are the map's sources."""
    from services.lift.suggest import suggest_maps
    return await asyncio.to_thread(suggest_maps, state, near)


@router.get("/api/lift/datasets")
async def lift_list_datasets(dataset_id: Optional[str] = None, state=Depends(get_state)):
    """Loaded live-lift datasets (id, label, lift metadata); ``dataset_id`` narrows it to that one (404 unknown,
    409 not a live-lift dataset)."""
    from services.lift.registration import require_enabled
    from services.lift.capability import is_lifted
    require_enabled()
    if dataset_id is not None:
        dataset = state.datasets.get(dataset_id)
        if dataset is None:
            raise HTTPException(404, "Dataset not found")
        if not is_lifted(dataset):
            raise HTTPException(409, "Not a live-lift dataset")
        ids = [dataset_id]
    else:
        ids = [did for did in state.dataset_order if is_lifted(state.datasets.get(did))]
    out = []
    for did in ids:
        d = state.datasets[did]
        out.append({"id": did, "label": getattr(d, "label", did), "live_lift": d.live_lift.to_dict()})
    return {"datasets": out}


@router.post("/api/lift/datasets")
async def lift_add_dataset(req: LiftDatasetRequest, state=Depends(get_state)):
    from services.lift.registration import add_live_lift_dataset
    return await asyncio.to_thread(add_live_lift_dataset, state, paths=req.paths, manifest=req.manifest,
                                   haplotypes=req.haplotypes, settings=req.settings, label=req.label,
                                   source_fasta=req.source_fasta)


@router.post("/api/lift/datasets/{dataset_id}/settings")
async def lift_update_settings(dataset_id: str, req: LiftSettingsRequest, state=Depends(get_state)):
    from services.lift.registration import update_settings
    return update_settings(state, dataset_id, req.settings, req.haplotypes)


def _navigation_config(state, dataset_id, key=None):
    from services.lift.registration import require_enabled
    from services.lift.capability import is_lifted
    require_enabled()
    dataset = state.datasets.get(dataset_id)
    if dataset is None:
        raise HTTPException(404, "Dataset not found")
    if not is_lifted(dataset):
        raise HTTPException(409, "Navigation tables require a live-lift dataset")
    config = dataset.live_lift
    # A request names the lift_key it was made for: tables of other settings or
    # haplotypes (a browser-cached tile, say) are never answered for it.
    if key is not None:
        try:
            current = config.key()
        except OSError as exc:
            raise HTTPException(409, f"Lift map unavailable: {exc}") from exc
        if key != current:
            raise HTTPException(409, "Stale lift key: the dataset's map, haplotypes or settings changed")
    return config


@router.get("/api/lift/summary")
async def lift_summary(dataset_id: str, key: Optional[str] = None, state=Depends(get_state)):
    """Map summary (§5.1): one row per chain ``[target, t_start, t_end, source,
    q_start, q_end, strand, hap, primary_span_bp, aligned_bp]`` (row index =
    chain index) with ``selected`` flags for the dataset's haplotypes."""
    from services.lift.navigation import served_summary
    config = _navigation_config(state, dataset_id, key)
    try:
        return await asyncio.to_thread(served_summary, config)
    except OSError as exc:
        raise HTTPException(409, f"Lift map unavailable: {exc}") from exc


@router.get("/api/lift/outline")
async def lift_outline(dataset_id: str, chrom: Optional[str] = None, source: Optional[str] = None,
                       key: Optional[str] = None, state=Depends(get_state)):
    """Coarse outline (§5.1) of a target chromosome (``chrom``) or of one
    source contig (``source``): ``[t_start, t_end, q_start, q_end, strand,
    chain, max_drift]`` (source rows add the target name), selected
    haplotypes only."""
    from services.lift.navigation import served_outline
    if (chrom is None) == (source is None):
        raise HTTPException(422, "Give exactly one of chrom or source")
    config = _navigation_config(state, dataset_id, key)
    try:
        return await asyncio.to_thread(served_outline, config, chrom=chrom, source=source)
    except KeyError:
        raise HTTPException(404, "Not in this dataset's lift map") from None
    except OSError as exc:
        raise HTTPException(409, f"Lift map unavailable: {exc}") from exc


@router.get("/api/lift/tiles")
async def lift_tile(dataset_id: str, side: str = Query(..., pattern="^(target|source)$"), contig: str = Query(...),
                    tile: int = Query(..., ge=0), key: Optional[str] = None, state=Depends(get_state)):
    """One exact 1 Mb navigation tile (delta-varint, services/lift/navigation.py)."""
    from fastapi.responses import Response
    from services.lift.navigation import served_tile
    config = _navigation_config(state, dataset_id, key)
    try:
        blob = await asyncio.to_thread(served_tile, config, side, contig, tile)
    except KeyError:
        raise HTTPException(404, "Not in this dataset's lift map") from None
    except OSError as exc:
        raise HTTPException(409, f"Lift map unavailable: {exc}") from exc
    # Only a request naming the lift_key may be cached: its URL changes with the key.
    cache = "private, max-age=3600, immutable" if key is not None else "no-cache"
    return Response(blob, media_type="application/octet-stream",
                    headers={"Cache-Control": cache, "X-Lift-Key": config.key()})


@router.get("/api/lift/pieces")
async def lift_pieces(dataset_id: str, chrom: str, start: int = Query(..., ge=0), end: int = Query(..., ge=1),
                      hap: Optional[str] = None, alternatives: Optional[bool] = None,
                      min_bp: int = Query(0, ge=0), key: Optional[str] = None, state=Depends(get_state)):
    """Ribbon data (§5.2): pieces and primary-chain gaps of a target window."""
    from services.lift.navigation import served_pieces
    if end <= start:
        raise HTTPException(422, "end must be greater than start")
    if end - start > 50_000_000:
        raise HTTPException(413, "Zoom in to draw the lift ribbon")
    config = _navigation_config(state, dataset_id, key)
    try:
        return await asyncio.to_thread(served_pieces, config, chrom, start, end, hap=hap,
                                       alternatives=alternatives, min_bp=min_bp)
    except KeyError:
        raise HTTPException(404, "Not in this dataset's lift map") from None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(409, f"Lift map unavailable: {exc}") from exc


def _difference_dataset(state, dataset_id, chrom):
    from services.lift.registration import require_enabled
    from services.lift.capability import is_lifted, require
    require_enabled()
    dataset = state.datasets.get(dataset_id)
    if dataset is None:
        raise HTTPException(404, "Dataset not found")
    if not is_lifted(dataset):
        raise HTTPException(409, "Differences require a live-lift dataset")
    require(dataset, "differences")
    if chrom not in dataset.live_lift.handle.map.targets:
        raise HTTPException(404, "Chromosome not in lift map")
    return dataset


@router.get("/api/lift/differences")
async def lift_differences(dataset_id: str, chrom: str, start: int = Query(..., ge=0),
                           end: int = Query(..., ge=0), lift_hap: Optional[str] = None,
                           min_bp: int = Query(0, ge=0), detail_bp: int = Query(250_000, ge=1),
                           native_dataset_id: Optional[str] = None, state=Depends(get_state)):
    """Assembly strip; exact JSON schema is in services.lift.differences.
    Optional native_dataset_id attaches the existing display SV summary at a
    50 bp floor as ``native_summary`` and matches its indexed clusters to
    assembly items (``read_candidates``). The legacy ``novel`` array contains
    unmatched read events with explicitly unassessed assembly comparison.
    """
    dataset = _difference_dataset(state, dataset_id, chrom)
    if end <= start:
        raise HTTPException(422, "end must be greater than start")
    if native_dataset_id:
        native = state.datasets.get(native_dataset_id)
        if native is None or native.data_type != "bam":
            raise HTTPException(422, "native_dataset_id must name a native BAM dataset")

    def build():
        from services.lift.differences import differences_for_region, annotate_read_evidence, assembly_items_for_region
        payload = differences_for_region(state, dataset, chrom, start, end, lift_hap=lift_hap,
                                          min_bp=min_bp, detail_bp=detail_bp)
        if native_dataset_id:
            from services.read_endpoint import _compact_reads_payload
            native_payload = _compact_reads_payload(state, dataset_id=native_dataset_id, chrom=chrom,
                                                      start=start, end=end, min_sv_len=50, include_sv_summary=True)
            summary = native_payload.get("sv_summary") or {"min_len": 50, "clusters": [], "scope": "display"}
            summary = {**summary, "dataset_id": native_dataset_id,
                       "clusters": [{**c, "source": "reads"} for c in summary.get("clusters", [])]}
            payload["native_summary"] = summary
            all_items = assembly_items_for_region(dataset.live_lift, chrom, start, end, lift_hap=lift_hap)
            payload["novel"] = annotate_read_evidence(all_items, summary["clusters"])
            support = {i["id"]: {k: i[k] for k in ("read_support", "read_candidates")} for i in all_items if "read_support" in i}
            for item in payload["items"]:
                if item["id"] in support:
                    item.update(support[item["id"]])
        return payload

    return await asyncio.to_thread(build)


@router.get("/api/lift/difference_sequence")
async def lift_difference_sequence(dataset_id: str, chrom: str, item_id: str, pos: int = Query(..., ge=0),
                                   offset: int = Query(0, ge=0), limit: int = Query(50_000, ge=1, le=50_000),
                                   allele: str = Query("alternate", pattern="^(reference|alternate)$"),
                                   state=Depends(get_state)):
    from services.lift.differences import difference_sequence
    dataset = _difference_dataset(state, dataset_id, chrom)
    return await asyncio.to_thread(difference_sequence, dataset, chrom, pos, item_id, offset=offset, limit=limit,
                                   allele=allele, reference=getattr(state, "fasta", None))


@router.get("/api/lift/difference_reads")
async def lift_difference_reads(dataset_id: str, chrom: str, pos: int = Query(..., ge=0),
                                end: Optional[int] = Query(None, ge=0), lift_hap: Optional[str] = None,
                                item_id: Optional[str] = None,
                                include_sequence: bool = False,
                                hidden_reads: Optional[str] = Query(None, description="JSON list of read ids hidden in this dataset (Hide read)"),
                                view_start: Optional[int] = Query(None, ge=0, description="The panel's view, for Spanning reads only"),
                                view_end: Optional[int] = Query(None, ge=0),
                                state=Depends(get_state)):
    """Inspect lifted read alleles and chromatin; end defaults to pos+1.
    Explicit end=pos inspects a map insertion. At most 500 source records;
    ``capped`` reports truncation. The source/target strings have a 50 kb
    inspection limit, matching expandable insertion blocks.
    """
    from services.lift.differences import difference_reads
    dataset = _difference_dataset(state, dataset_id, chrom)
    end = pos + 1 if end is None else end
    if end < pos or end - pos > 50_000:
        raise HTTPException(422, "Inspection requires pos <= end <= pos+50000")
    hidden = None
    if hidden_reads:
        import json
        try:
            hidden = json.loads(hidden_reads)
        except ValueError:
            raise HTTPException(422, "hidden_reads is a JSON list of read ids") from None
        if not isinstance(hidden, list):
            raise HTTPException(422, "hidden_reads is a JSON list of read ids")
    return await asyncio.to_thread(difference_reads, state, dataset, chrom, pos, end, lift_hap=lift_hap, item_id=item_id,
                                   include_sequence=include_sequence, hidden_reads=hidden,
                                   view=(view_start, view_end) if view_start is not None and view_end is not None
                                   and view_end > view_start else None)


class MoleculeProvenanceRequest(BaseModel):
    molecule_groups: list[list[str]] = Field(default_factory=list)
    joint_dedup: str = "off"


class DifferenceAnalysisRequest(BaseModel):
    dataset_id: str
    chrom: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    target: Optional[dict] = None
    analysis_scope: str = "lifted_only"
    native_dataset_id: Optional[str] = None
    include_duplicates: bool = False
    include_qcfail: bool = False
    projection_policy: Optional[dict] = None
    contexts: Optional[dict] = None
    view: Optional[list[int]] = Field(None, min_length=2, max_length=2)   # Spanning reads only (Codex 32 r3 #12)


async def _projected_analysis(req, feature, request, state):
    from services.background_work import Cancelled, cancelled_response, dataset_identity, run_background
    from services.differences.identity import content_id
    from services.differences.projection import ProjectionPolicy
    from services.differences.projected_service import projected_analysis
    from services.differences.policy import SearchPolicy
    from services.reconstruction_budget import ResourceResult
    try:
        dataset = _difference_dataset(state, req.dataset_id, req.chrom)
    except OSError as exc:
        from services.lift.capability import is_lifted
        dataset = state.datasets.get(req.dataset_id)
        if req.analysis_scope != "combined" or not req.native_dataset_id or not is_lifted(dataset):
            raise HTTPException(409, "Lift map unavailable") from exc
    try:
        options = dict(req.projection_policy or {})
        if "search" in options:
            options["search"] = SearchPolicy(**options["search"])
        options.setdefault("cohort_alternatives", dataset.live_lift.settings.cohort_alternatives)
        policy = ProjectionPolicy(**options)
        ids = [req.dataset_id, *([req.native_dataset_id] if req.native_dataset_id else [])]
        try:
            identity = dataset_identity(state, ids)
        except OSError:
            from services.background_work import file_identity
            identity = (dataset_identity(state, [req.native_dataset_id]),
                        "map_unavailable", file_identity(dataset.paths), repr(dataset.live_lift.settings))
        from services.read_policy import analysis_policy_key, workspace_read_settings_key
        key = ("difference_"+feature, id(state), policy.version, content_id("request", req.model_dump()),
               analysis_policy_key(state), workspace_read_settings_key(state), identity)
        return await run_background(request, key, projected_analysis, state, dataset,
            chrom=req.chrom, start=req.start, end=req.end, feature=feature, target=req.target,
            policy=policy, include_duplicates=req.include_duplicates, include_qcfail=req.include_qcfail, contexts=req.contexts,
            native_dataset_id=req.native_dataset_id, analysis_scope=req.analysis_scope,
            view=tuple(req.view) if req.view and 0 <= req.view[0] < req.view[1] else None)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except ResourceResult as exc:
        return {**exc.payload(), "targets": []}
    except Cancelled:
        return cancelled_response()


@router.post("/api/lift/analysis/summary")
async def lift_difference_summary(req: DifferenceAnalysisRequest, request: Request, state=Depends(get_state)):
    """Composed read discovery at the fixed 10 bp floor, one molecule per target."""
    return await _projected_analysis(req, "summary", request, state)


@router.post("/api/lift/analysis/split")
async def lift_difference_split(req: DifferenceAnalysisRequest, request: Request, state=Depends(get_state)):
    """Frozen geometry/exact target calls and qualified row fan-out for splits/highlights."""
    return await _projected_analysis(req, "split", request, state)


@router.post("/api/lift/provenance/{dataset_id}")
async def lift_molecule_provenance(dataset_id: str, req: MoleculeProvenanceRequest, state=Depends(get_state)):
    """Declare sharing with a native BAM; QNAME alone never establishes identity."""
    from services.lift.registration import require_enabled, update_settings
    from services.lift.capability import is_bam_backed, is_lifted
    from services.lift.live_lift import LiftSettings
    require_enabled()
    dataset = state.get_dataset(dataset_id)
    if not dataset or not is_bam_backed(dataset):
        raise HTTPException(422, "Molecule provenance requires a BAM dataset")
    try:
        settings = LiftSettings(molecule_groups=req.molecule_groups, joint_dedup=req.joint_dedup)
        if any(path not in dataset.paths for path, label in settings.molecule_groups):
            raise ValueError("Provenance must name a BAM in this dataset")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if is_lifted(dataset):
        return update_settings(state, dataset_id, dict(molecule_groups=settings.as_dict()["molecule_groups"], joint_dedup=settings.joint_dedup), None)
    from services.genome_loading import state_lock
    new_groups = settings.as_dict()["molecule_groups"]
    new_dedup = settings.joint_dedup
    changed = False
    with state_lock(state):
        old_groups = [list(p) for p in (getattr(dataset, "molecule_groups", None) or ())]
        old_dedup = getattr(dataset, "joint_dedup", "off")
        if new_groups != old_groups or new_dedup != old_dedup:
            changed = True
            dataset.molecule_groups = new_groups
            dataset.joint_dedup = new_dedup
            # Changing native provenance changes qualified alignment-record identities, so clear
            # any previously published clustering state alongside bumping cluster_fit_revision
            # (matching update_settings for lifted datasets; Round 30 H3). Unchanged resubmissions
            # are idempotent and preserve existing fits + rollback receipts (Round 31 M9).
            dataset.cluster_assignments = {}
            dataset.cluster_fit_id = None
            dataset.cluster_fit_revision = int(getattr(dataset, "cluster_fit_revision", 0) or 0) + 1
            dataset.cluster_element_info = None
            dataset.cluster_peak_regions = None
            dataset.cluster_feature_settings = None
            dataset.cluster_preparation_sampling = None
            dataset.cluster_refill_added = None
            dataset.sorted_indices = None
    if changed:
        from services.dataset_registration import invalidate_dataset_caches
        invalidate_dataset_caches(state, dataset_id)
    return {"success": True, "dataset": dataset.to_dict()}


@router.post("/api/lift/export_bam")
def lift_export_bam(payload: dict, state=Depends(get_state)):  # sync: BAM I/O in the threadpool
    """A BAM of a lifted dataset's named reads (Export data > Reads > BAM subset; graph primary G8): their records on
    the source assembly, in the source windows the target region ``chrom:start-end`` lifts from. Cohort identities
    and record keys (lifted and graph rows) name their QNAMEs. Body as ``/api/reads/export_bam``."""
    import os
    import tempfile
    from fastapi.responses import FileResponse, JSONResponse
    from starlette.background import BackgroundTask
    from services.lift.capability import is_lifted
    from services.lift.cohort import raw_qnames
    from services.lift.live_lift import LiftRefused
    from services.lift.registration import require_enabled
    from services.read_bam_subset import SubsetError, lifted_source_windows, write_read_subset_bam
    from services.runtime import get_public_mode
    from utils.responses import content_disposition

    require_enabled()
    if get_public_mode():
        return JSONResponse({"success": False, "error": "BAM export is disabled in public mode"}, status_code=403)
    payload = payload if isinstance(payload, dict) else {}
    dataset = state.datasets.get(payload.get("dataset_id"))
    if dataset is None or not is_lifted(dataset):
        return JSONResponse({"success": False, "error": "Not a lifted dataset"}, status_code=404)
    read_ids = payload.get("read_ids") or []
    try:
        chrom = str(payload["chrom"])
        start, end = int(payload["start"]), int(payload["end"])
    except (KeyError, TypeError, ValueError):
        return JSONResponse({"success": False, "error": "chrom, start and end are required"}, status_code=400)
    if not isinstance(read_ids, list) or end <= start:
        return JSONResponse({"success": False, "error": "read_ids must be a list and end greater than start"}, status_code=400)
    try:
        windows = lifted_source_windows(dataset, chrom, start, end)
    except LiftRefused as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=exc.status)
    except KeyError:
        return JSONResponse({"success": False, "error": f"{chrom} is not in this dataset's lift map"}, status_code=404)
    if not windows:
        return JSONResponse({"success": False, "error": "No source sequence lifts to this region"}, status_code=404)
    qnames = sorted(raw_qnames([str(r) for r in read_ids], dataset))
    from services.server_activity import track_activity
    fd, out_path = tempfile.mkstemp(prefix="fiberbrowser-subset-", suffix=".bam")
    os.close(fd)
    try:
        with track_activity("export", "Exporting BAM…", state=state, dataset=dataset.id, phase="writing BAM", total=len(qnames), unit="reads"):
            result = write_read_subset_bam(state, dataset.id, chrom, start, end, qnames, out_path, source_windows=windows)
    except SubsetError as exc:
        os.unlink(out_path)
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001 - reported to the user
        os.unlink(out_path)
        return JSONResponse({"success": False, "error": f"Could not write the BAM: {exc}"}, status_code=500)
    if result["reads"] == 0 and result.get("hidden"):
        os.unlink(out_path)
        from services.read_bam_subset import filtered_empty_response
        return filtered_empty_response(result)
    if result["reads"] == 0:
        os.unlink(out_path)
        return JSONResponse({"success": False, "error": "None of these reads align in this region"}, status_code=404)
    stem = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in (dataset.label or dataset.id))
    contigs = "+".join(sorted({c for c, _a, _b in windows}))
    filename = f"{stem}_source_{contigs}_{result['reads']}reads.bam"
    return FileResponse(out_path, media_type="application/octet-stream",
                        headers={"Content-Disposition": content_disposition(filename),
                                 "X-FiberBrowser-Reads": str(result["reads"]),
                                 "X-FiberBrowser-Missing": str(len(result["missing"])),
                                 "X-FiberBrowser-Source-Contigs": contigs},
                        background=BackgroundTask(os.unlink, out_path))
