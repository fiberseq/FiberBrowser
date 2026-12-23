"""State rules (Find > State rules, HUB_32 P5b): the engine's input, labelling, rule-set files, anchor tables, state
layers and BAM writing. The engine is services/state_rules.py (the twin of the browser's), the server side
services/state_rules_runtime.py."""
from __future__ import annotations

import asyncio
import json
import os

from fastapi import APIRouter, Depends, HTTPException

from state.dependencies import get_state

router = APIRouter(tags=["state-rules"])


def _body(request) -> dict:
    if not isinstance(request, dict):
        raise HTTPException(status_code=422, detail="Request must be an object")
    return request


def _max_reads(b: dict, default: int) -> int:
    """The request's read cap: absent (None) the default; 0 or negative: every read (never the default; audit 63 e2)."""
    v = b.get("max_reads")
    if v is None or v == "":
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="max_reads must be an integer")


def _local(path) -> str:
    from services.local_paths import normalize_local_path
    if not isinstance(path, str) or not path.strip():
        raise HTTPException(status_code=422, detail="Give a file path")
    return normalize_local_path(path.strip())


async def _run(fn, *args, **kwargs):
    from services.state_rules_runtime import StateRulesError
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except StateRulesError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


async def _write(fn, *args, **kwargs):
    """``_run`` for a write: a lab server's refusal of the place is a 403."""
    from services.lab.paths import PathDenied
    try:
        return await _run(fn, *args, **kwargs)
    except PathDenied as error:
        raise HTTPException(status_code=403, detail=str(error)) from error


def _view(b: dict):
    """The view the run was asked from, ``[start, end]`` (Spanning reads only spans it, as the read track's does)."""
    v = b.get("view")
    return (int(v[0]), int(v[1])) if isinstance(v, (list, tuple)) and len(v) == 2 and all(_opt_int(x) is not None for x in v) else None


def _hidden(b: dict):
    """The reads hidden with Hide read, {dataset: [read ids]} (the browser's panels; BrowserClient's hidden_reads)."""
    h = b.get("hidden_reads")
    if not isinstance(h, dict):
        return None
    return {str(k): [str(x) for x in v if x] for k, v in h.items() if isinstance(v, list)}


def _read_ids(b: dict):
    """The reads the panels show when they restrict them (Keep only, focus), {dataset: [read ids]}; absent: all."""
    h = b.get("read_ids")
    if not isinstance(h, dict):
        return None
    return {str(k): [str(x) for x in v if x] for k, v in h.items() if isinstance(v, list)}


def _opt_int(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


@router.post("/api/state_rules/input")
async def state_rules_input(request: dict, state=Depends(get_state)):
    """The engine's input over the anchors' windows: reads (span, calls per layer, absolute coordinates) per dataset,
    the normalised anchors, and which states a dataset's BAM already carries (``precomputed``)."""
    from services.state_rules_runtime import build_input, MAX_READS_DEFAULT
    b = _body(request)
    return await _run(build_input, state, rules=b.get("rules"), anchors=b.get("anchors"), dataset_ids=b.get("dataset_ids"),
                      chrom=b.get("chrom"), start=_opt_int(b.get("start")), end=_opt_int(b.get("end")),
                      max_reads=_max_reads(b, MAX_READS_DEFAULT), view=_view(b), hidden_reads=_hidden(b), read_ids=_read_ids(b))


@router.post("/api/state_rules/label")
async def state_rules_label(request: dict, state=Depends(get_state)):
    """Label the reads at the anchors with the Python engine: the table (Wilson intervals), TSV, mode ('rules' or
    'precomputed') and, with ``layers`` (default true), the states as read layers ``st_<id>``."""
    from services.state_rules_runtime import label, MAX_READS_DEFAULT
    b = _body(request)
    joint = b.get("joint")
    out = await _run(label, state, rules=b.get("rules"), anchors=b.get("anchors"), dataset_ids=b.get("dataset_ids"),
                     chrom=b.get("chrom"), start=_opt_int(b.get("start")), end=_opt_int(b.get("end")),
                     layers=b.get("layers", True) is not False, max_reads=_max_reads(b, MAX_READS_DEFAULT),
                     rows=bool(b.get("rows")), joint=tuple(joint) if isinstance(joint, list) and len(joint) == 2 else None,
                     view=_view(b), hidden_reads=_hidden(b), read_ids=_read_ids(b))
    if out.get("layers"):
        # The datasets with their new layers (the browser replaces its dataset list, as after attaching a bundle).
        out["dataset_list"] = [state.datasets[d].to_dict() for d in getattr(state, "dataset_order", []) if d in state.datasets]
    return out


@router.post("/api/state_rules/clear_layers")
async def state_rules_clear_layers(state=Depends(get_state)):
    """Remove the state layers (every dataset)."""
    from services.state_rules_runtime import clear_layers
    removed = await asyncio.to_thread(clear_layers, state)
    datasets = [state.datasets[d].to_dict() for d in getattr(state, "dataset_order", []) if d in state.datasets]
    return {"removed": removed, "datasets": datasets}


@router.get("/api/state_rules/default")
async def state_rules_default():
    """The built-in illustrative rule set (not tuned to any data) and the schema id."""
    from services.state_rules import ILLUSTRATIVE_RULES, STATE_RULES_SCHEMA
    return {"schema": STATE_RULES_SCHEMA, "rules": ILLUSTRATIVE_RULES}


@router.post("/api/state_rules/load")
async def state_rules_load(request: dict):
    """Read a rule-set JSON file (``path``) and normalise it."""
    from services.state_rules import normalize_rule_set
    path = _local(_body(request).get("path"))

    def go():
        if not os.path.isfile(path):
            raise ValueError(f"No such file: {os.path.basename(path)}")
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        return {"path": path, "rules": normalize_rule_set(raw)}
    return await _run(go)


@router.post("/api/state_rules/save")
async def state_rules_save(request: dict):
    """Write a rule set (normalised) to ``path`` as JSON (``*.staterules.json`` is added when the name has no .json)."""
    from services.state_rules import normalize_rule_set
    from services.lab.paths import PathDenied, confine
    from services.state_rules_runtime import replace_file
    b = _body(request)
    path = _local(b.get("path"))
    if not path.lower().endswith(".json"):
        path += ".staterules.json"
    try:
        confine(path, write=True)  # the final name (a lab server: a writable data root)
    except PathDenied as error:
        raise HTTPException(status_code=403, detail=str(error)) from error

    def go():
        rules = normalize_rule_set(b.get("rules"))
        replace_file(path, (json.dumps(rules, indent=1) + "\n").encode("utf-8"))  # checked again, never through a link
        return {"path": path, "rules": rules}
    return await _write(go)


@router.post("/api/state_rules/anchors")
async def state_rules_anchors(request: dict):
    """Anchors from a file (``path``) or text (``text``): BED sites, or a TSS/TES table (chrom, pos or tss, strand,
    name, kind, tes); ``bed_anchor``: 'centre' (default) or 'start'."""
    from services.state_rules import parse_anchor_table
    b = _body(request)
    bed_anchor = "start" if b.get("bed_anchor") == "start" else "centre"
    if isinstance(b.get("text"), str):
        return {"anchors": parse_anchor_table(b["text"], bed_anchor)}
    path = _local(b.get("path"))

    def go():
        if not os.path.isfile(path):
            raise ValueError(f"No such file: {os.path.basename(path)}")
        if os.path.getsize(path) > 50_000_000:
            raise ValueError("The anchor file is over 50 MB: split it, or label genome-wide with the FiberHMM command")
        opener = open
        if path.endswith(".gz"):
            import gzip
            opener = gzip.open
        with opener(path, "rt", encoding="utf-8") as fh:
            return {"path": path, "anchors": parse_anchor_table(fh.read(), bed_anchor)}
    return await _run(go)


@router.post("/api/state_rules/write_bam")
async def state_rules_write_bam(request: dict, state=Depends(get_state)):
    """Write a dataset's records over the anchors' windows with the state layers in their MA tags (``output``: a .bam
    path). Whole BAMs are labelled by the FiberHMM command (fiberhmm-label-states)."""
    from services import state_rules as sr
    from services.state_rules_runtime import region_for, write_state_bam
    b = _body(request)
    out = _local(b.get("output"))
    ds = state.datasets.get(b.get("dataset_id")) if b.get("dataset_id") else (
        state.datasets.get(state.dataset_order[0]) if getattr(state, "dataset_order", None) else None)
    if ds is None:
        raise HTTPException(status_code=422, detail="No such dataset")
    if getattr(ds, "data_type", None) != "bam":
        raise HTTPException(status_code=422, detail="Writing state layers needs a BAM dataset (MA tags); this dataset is not one")
    if not out.lower().endswith(".bam"):
        raise HTTPException(status_code=422, detail="The output must be a .bam path")
    from services.lab.paths import PathDenied, confine
    try:
        confine(out, write=True)  # a lab server: a writable data root (checked again where it is written)
    except PathDenied as error:
        raise HTTPException(status_code=403, detail=str(error)) from error
    rules = sr.normalize_rule_set(b.get("rules"))
    anchors = [a for a in (sr.normalize_anchor(x) for x in (b.get("anchors") or [])) if a]
    chrom = b.get("chrom") or (anchors[0]["chrom"] if anchors else None)
    if not chrom:
        raise HTTPException(status_code=422, detail="No anchors")
    from services.state_rules_runtime import StateRulesError, refuse_mixed_chromosomes
    try:
        refuse_mixed_chromosomes(anchors, chrom)
    except StateRulesError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    # One spelling before the bounds (chr1 / 1 are one chromosome): every anchor's windows are in the span (audit 63 o1).
    # One anchor per id (the first; audit 63 e5): a duplicated id at another position never widens the export.
    anchors = sr.unique_anchors([dict(a, chrom=chrom) for a in anchors])
    span = region_for(anchors, rules, chrom)
    if span is None:
        raise HTTPException(status_code=422, detail=f"No anchor on {chrom}")
    # Every loaded input (any dataset's BAM and index), by file identity: links to them are refused too.
    protect = [p for d in state.datasets.values() for p in (getattr(d, "paths", None) or [getattr(d, "path", None)]) if p]
    return await _write(write_state_bam, list(ds.paths), out, rules=rules, anchors=anchors, chrom=chrom,
                        start=span[0], end=span[1], protect=protect, view=_view(b), state=state, dataset_id=ds.id,
                        hidden_reads=_hidden(b), read_ids=_read_ids(b))
