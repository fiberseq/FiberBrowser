"""Clustering on graph columns (DESIGN_GRAPH_PRIMARY §2.4–2.6, §3.4–3.5; graph primary G2/G4/G5).

One run clusters every canonical observation in view — a (dataset, path) of a graph host's members, or a linear
dataset on the target — once, on graph node columns, and the browser fans the labels out to every panel showing
that observation (pop-outs add no observations, so opening one never changes the fit).

- **Tiles** (``fetch_tiles``): fixed 10 kb target cells, each requested as a 14 kb interval with the target and one
  source path, cached by package revisions, target, source and cell.
- **Columns** (``services/graph_panel/columns.py``): node columns per region, every observation's blocks, the shared
  features and the carrier sets.
- **Rows** (``graph_window_rows``): a graph observation's rows on its path's own coordinates, decoded and composed as
  the graph reads are (one identity piece over the source contig, the map's haplotype on the piece, the map's molecule
  groups) but without display filtering, then prepared as the dataset's analysis cohort. Each row's ``analysis_id``
  records the graph piece as the primary placement, as the graph wire's ``aid`` does, so labels land on drawn rows; a
  linear row of the same record finds its label through its record key.
- **Stage 1** fits the shared features over every participating observation (``/api/cluster-regions``'s engine with
  graph-source windows). **Stage 2** (``refineWithinCarriers``, §2.6): for each carrier set in order, the carriers of
  each current cluster ``Ci`` are subclustered on the set's carrier-only features into ``Ci.0 … Ci.m−1``; non-carriers
  keep ``Ci``.
- **The durable model** (§3.5): each stage's model as fitted, its realised samples, widths, a geometry digest and the
  settings snapshot. ``assign`` rebuilds the geometry from the tiles, refuses a changed digest or snapshot ("settings
  or geometry changed: cluster again"), and assigns stage 1, then each refinement within carriers only.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from typing import Optional

from services.graph_panel import columns as gc

WINDOW_PAD_BP = 1_000
MAX_REGIONS = 32
_TILES: "OrderedDict[tuple, dict]" = OrderedDict()
_TILES_MAX = 512
_TILES_LOCK = threading.Lock()
_ROWS: "OrderedDict[tuple, tuple]" = OrderedDict()
_ROWS_MAX = 32
_ROWS_LOCK = threading.Lock()


class GraphRunError(ValueError):
    def __init__(self, message: str, code: str = "invalid_request", status: int = 422):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass(frozen=True)
class GraphSource:
    """A graph-source window's rows: a lifted dataset's records on one package path's source contig."""
    dataset_id: str
    binding: str
    contig: str


# ── Tiles ───────────────────────────────────────────────────────────────────

def _tile_key(reg, target: str, source: Optional[str], cell: int) -> tuple:
    r = reg.revisions
    return (reg.id, r["package"], r["graph"], r["db"], r["maps"], target, source, cell)


async def fetch_tiles(reg, target: str, sources: list[Optional[str]], cells: list[int]) -> dict:
    """``{source: {cell: topology}}`` (source None: the target alone), one request per (path, cell), cached."""
    from services.graph_panel import service
    from services.graph_panel.pool import JobError
    tb = reg.binding(target)
    size = tb.get("size") if tb else None
    out: dict = {}
    for source in sources:
        got = out.setdefault(source, {})
        for cell in cells:
            key = _tile_key(reg, target, source, cell)
            with _TILES_LOCK:
                hit = _TILES.get(key)
                if hit is not None:
                    _TILES.move_to_end(key)
            if hit is None:
                a, b = gc.tile_interval(cell, size)
                request = {"target": target, "interval": {"start": a, "end": b},
                           "selected": [target] + ([source] if source and source != target else []),
                           "context_bp": 0, "snarls": "none"}
                rid = f"cols-{hashlib.sha1(repr(key).encode()).hexdigest()[:16]}"
                try:
                    frame = await service.pool().submit(reg, "query", {"request": request}, request_id=rid,
                                                        panel_id=rid, generation=0)
                except JobError as exc:
                    raise GraphRunError(f"The graph tile {a:,}–{b:,} could not be read: {exc}", "tile_failed", 502) from None
                hit = frame["result"]
                with _TILES_LOCK:
                    _TILES[key] = hit
                    while len(_TILES) > _TILES_MAX:
                        _TILES.popitem(last=False)
            got[cell] = hit
    return out


def clear_caches() -> None:
    with _TILES_LOCK:
        _TILES.clear()
    with _ROWS_LOCK:
        _ROWS.clear()


# ── Rows ────────────────────────────────────────────────────────────────────

def _loader_options(state) -> dict:
    from services.graph_panel.reads import loader_options
    # The graph display's own options (Min footprints included): analyses read the rows the panel shows.
    return loader_options(state)


def graph_window_rows(state, source: GraphSource, start: int, end: int, cache: Optional[dict] = None):
    """A graph-source window's analysis rows (relative to ``start``, clipped to ``[start, end)``) and its cohort
    description. Display filtering never applies; the dataset's cohort settings do (§2.6)."""
    from services.graph_panel.reads import (_Plan, _settings, contig_length, dataset_revision, source_haplotype)
    from services.lift.cohort import prepare_lift_cohort
    from services.lift.compose import lift_compact_reads
    from services.lift.live_lift import LoadBudget, decode_source_records, row_touches_region
    dataset = state.datasets.get(source.dataset_id)
    if dataset is None or getattr(dataset, "live_lift", None) is None:
        raise GraphRunError("A graph path's reads come from a lifted dataset that is no longer loaded")
    settings = _settings(dataset)
    options = _loader_options(state)
    from services.signal_evidence import signal_filter_key
    # (The request's signal read filters decide which records the loader keeps: part of the key.)
    key = (source, dataset_revision(dataset), int(start), int(end), json.dumps(settings.as_dict(), sort_keys=True),
           json.dumps(options, sort_keys=True, default=str), signal_filter_key())
    if cache is not None and key in cache:
        return cache[key]
    with _ROWS_LOCK:
        hit = _ROWS.get(key)
        if hit is not None:
            _ROWS.move_to_end(key)
    if hit is None:
        size = contig_length(dataset, source.contig)
        if size is None:
            raise GraphRunError(f"The dataset's BAM has no contig {source.contig}")
        a, b = max(0, int(start)), min(int(size), int(end))
        hap, _labels = source_haplotype(dataset, source.contig)
        plan = _Plan(source.contig, size, [(a, b)], hap or source.binding, (a, b))
        budget, counts = LoadBudget(), {}
        decoded = decode_source_records(list(dataset.paths), plan, loader_options=options, budget=budget,
                                        counts=counts, sampler=None,
                                        include_supplementary=settings.load_supplementaries)
        if budget.truncated:
            raise GraphRunError("This graph region holds too many reads to cluster at once: choose smaller regions",
                                "selection_limit", 413)
        rows = lift_compact_reads(decoded, plan, handle=None, region_start=a, region_end=b, settings=settings,
                                  key=f"graph:{source.binding}", dataset_id=dataset.id, counts=counts,
                                  loader_options=options,
                                  molecule_groups=settings.molecule_group_map(list(dataset.paths), dataset.id))
        rows = [r for r in rows if row_touches_region(r, b - a)]
        # The graph's one piece is the primary placement (as the graph wire's aid records it, reads.row_identity).
        rows = [{**r, "live_lift": {**r["live_lift"], "placement": "primary"}} for r in rows]
        cohort = prepare_lift_cohort(rows, "analysis", settings, None)
        hit = (cohort.rows, cohort.description)
        with _ROWS_LOCK:
            _ROWS[key] = hit
            while len(_ROWS) > _ROWS_MAX:
                _ROWS.popitem(last=False)
    # The active call-quality gates, as every working set applies them (review G4: native and graph observations of
    # the same evidence must give the same values); cached rows stay ungated.
    from services.read_quality_filters import active_quality_filters, apply_quality_filters
    gates = active_quality_filters(state)
    if gates:
        hit = ([g for r in hit[0] if (g := apply_quality_filters(r, gates)) is not None], hit[1])
    if cache is not None:
        cache[key] = hit
    return hit


# ── Requests ────────────────────────────────────────────────────────────────

def _int(v, name):
    if not isinstance(v, int) or isinstance(v, bool):
        raise GraphRunError(f"{name} must be an integer")
    return v


def parse(state, reg, body: dict) -> dict:
    """Validate a graph cluster request against the registration and the loaded datasets."""
    from services.graph_panel.reads import read_bindings
    target = body.get("target")
    tb = reg.binding(str(target)) if isinstance(target, str) else None
    if tb is None or target not in {m.get("target") for m in reg.maps}:
        raise GraphRunError(f"unknown target binding {target!r}")
    regions = body.get("regions")
    if not isinstance(regions, list) or not regions or len(regions) > MAX_REGIONS:
        raise GraphRunError(f"regions must list 1–{MAX_REGIONS} target spans")
    parsed_regions = []
    for r in regions:
        if not isinstance(r, dict):
            raise GraphRunError("a region is {start, end, mode}")
        a, b = _int(r.get("start"), "region start"), _int(r.get("end"), "region end")
        if a < 0 or b <= a:
            raise GraphRunError("regions are half-open target spans with end > start")
        if b - a > gc.MAX_FEATURE_BP:
            raise GraphRunError(f"A graph region is at most {gc.MAX_FEATURE_BP:,} bp", "selection_limit", 413)
        parsed_regions.append({"start": a, "end": b, "mode": str(r.get("mode") or "accessibility")})
    ordered = sorted(parsed_regions, key=lambda r: (r["start"], r["end"]))
    if any(x["end"] > y["start"] for x, y in zip(ordered, ordered[1:])):
        raise GraphRunError("Graph regions must not overlap")
    obs = body.get("observations")
    if not isinstance(obs, list) or not obs:
        raise GraphRunError("observations must list the run's (dataset, path) observations")
    bound = {b["dataset_id"]: b for b in read_bindings(state, reg)}
    out_obs = []
    for o in obs:
        if not isinstance(o, dict) or not isinstance(o.get("id"), str) or not o["id"]:
            raise GraphRunError("an observation is {id, dataset_id, kind, ...}")
        ds = str(o.get("dataset_id") or "")
        if ds not in state.datasets:
            raise GraphRunError(f"dataset {ds!r} is not loaded", "unknown_dataset", 404)
        kind = o.get("kind")
        read_ids = o.get("read_ids")
        if read_ids is not None and (not isinstance(read_ids, list) or not all(isinstance(x, str) for x in read_ids)):
            raise GraphRunError("read_ids must list ids")
        exact_read_ids = o.get("exact_read_ids", False)
        if not isinstance(exact_read_ids, bool):
            raise GraphRunError("exact_read_ids must be a boolean")
        filter_groups = o.get("filter_groups")
        if filter_groups is not None:
            if not isinstance(filter_groups, list) or not all(
                isinstance(g, list) and all(isinstance(x, str) for x in g) for g in filter_groups
            ):
                raise GraphRunError("filter_groups must list id lists")
        union_scopes_raw = o.get("union_scopes")
        union_scopes = None
        if union_scopes_raw is not None:
            from services.read_selection import validate_scope_dict
            try:
                union_scopes = validate_scope_dict({"union_scopes": union_scopes_raw})["union_scopes"]
            except ValueError as exc:
                raise GraphRunError(str(exc)) from None
        strand = o.get("strand")
        if strand not in (None, "CT", "GA"):
            raise GraphRunError("strand must be CT or GA")
        # Reads hidden in every panel this observation is drawn in (Hide read): never fitted (Codex round 3 #9).
        hidden = o.get("exclude_read_ids")
        if hidden is not None and (not isinstance(hidden, list) or not all(isinstance(x, str) for x in hidden)):
            raise GraphRunError("exclude_read_ids must list ids")
        if kind == "graph":
            binding = o.get("binding")
            paths = (bound.get(ds) or {}).get("paths") or {}
            if bound.get(ds, {}).get("kind") != "lifted" or binding not in paths:
                raise GraphRunError(f"dataset {ds!r} does not bind the package path {binding!r}")
            if binding not in {m.get("source") for m in reg.maps if m.get("target") == target}:
                raise GraphRunError(f"{binding!r} is not compared with the target {target!r} in this package")
            out_obs.append({"id": o["id"], "dataset_id": ds, "kind": "graph", "binding": binding,
                            "contig": paths[binding], "read_ids": read_ids, "exact_read_ids": exact_read_ids,
                            "filter_groups": filter_groups, "union_scopes": union_scopes,
                            "strand": strand, "exclude_read_ids": hidden})
        elif kind == "linear":
            chrom = str(o.get("chrom") or "")
            if chrom != (tb.get("path") or {}).get("contig"):
                raise GraphRunError(f"A linear observation must be on the target contig "
                                    f"{(tb.get('path') or {}).get('contig')}, not {chrom!r}")
            out_obs.append({"id": o["id"], "dataset_id": ds, "kind": "linear", "binding": None, "chrom": chrom,
                            "genome": o.get("genome"), "lift_hap": o.get("lift_hap"), "read_ids": read_ids,
                            "exact_read_ids": exact_read_ids, "filter_groups": filter_groups,
                            "union_scopes": union_scopes, "strand": strand, "exclude_read_ids": hidden})
        else:
            raise GraphRunError("observation kind must be graph or linear")
    ids = [o["id"] for o in out_obs]
    if len(set(ids)) != len(ids):
        raise GraphRunError("observation ids must be distinct")
    options = body.get("options") or {}
    if not isinstance(options, dict):
        raise GraphRunError("options must be an object")
    repeat_columns = options.get("repeat_columns", "exclude")
    if repeat_columns not in ("exclude", "by_occurrence"):
        raise GraphRunError("repeat_columns must be exclude or by_occurrence")
    carrier = options.get("carrier_features", "refine")
    if carrier not in ("refine", "drop"):
        raise GraphRunError("carrier_features must be refine or drop (masked fits are not available)")
    if options.get("coverage_rule", "require_all") != "require_all":
        raise GraphRunError("coverage_rule: only require_all is available")
    min_samples = options.get("carrier_min_samples", gc.DEFAULT_CARRIER_MIN_SAMPLES)
    if not isinstance(min_samples, int) or isinstance(min_samples, bool) or min_samples < 1:
        raise GraphRunError("carrier_min_samples must be a positive integer")
    # Canonical order: by observation id, so panel and lane permutations never change the fit.
    out_obs.sort(key=lambda o: o["id"])
    return {"target": target, "target_size": tb.get("size"), "regions": ordered, "observations": out_obs,
            "binding_order": [b["key"] for b in reg.bindings],
            # Every path compared with the target: insertion frames are canonical over the package, not the run.
            "compared": sorted({m.get("source") for m in reg.maps if m.get("target") == target and m.get("source")}),
            "options": {"repeat_columns": repeat_columns, "carrier_features": carrier, "coverage_rule": "require_all",
                        "insertions": options.get("insertions", "include") != "exclude",
                        "carrier_min_samples": min_samples}}


def _junction_span(r: dict, size: Optional[int]) -> Optional[tuple[int, int]]:
    """Where ``_absent_path_labels`` looks for a deletion's flanks around region ``r`` (None: no room)."""
    pad = max(0, min(JUNCTION_PAD_BP, (gc.MAX_FEATURE_BP - (r["end"] - r["start"])) // 2))
    if pad <= 0:
        return None
    return max(0, r["start"] - pad), (min(int(size), r["end"] + pad) if size else r["end"] + pad)


def needed_tiles(spec: dict, junctions: bool = False) -> tuple[list[Optional[str]], list[int]]:
    """Tiles of every path compared with the target when the run has a graph observation (canonical insertion
    frames read every package path, §2.3), else of the target alone. ``junctions``: also the cells around each
    region where a proven deletion's flanks are looked for (a deletion across a cell boundary; the geometry itself
    reads only the regions' own cells)."""
    graph = {o["binding"] for o in spec["observations"] if o["kind"] == "graph"}
    sources = sorted(graph | set(spec.get("compared") or ())) if graph else []
    cells = {c for r in spec["regions"] for c in gc.cells_for(r["start"], r["end"])}
    if junctions and graph:
        for r in spec["regions"]:
            span = _junction_span(r, spec.get("target_size"))
            if span:
                cells.update(gc.cells_for(*span))
    return (sources or [None]), sorted(cells)


# ── Geometry ────────────────────────────────────────────────────────────────

def build_geometry(spec: dict, tiles: dict):
    """Columns of every region and the run's stage plan, from the tile responses."""
    target = spec["target"]
    observations = [gc.Observation(o["id"], o["binding"]) for o in spec["observations"]]
    regions = []
    for i, r in enumerate(spec["regions"]):
        cells = gc.cells_for(r["start"], r["end"])
        all_results = [res for per in tiles.values() for c, res in per.items() if c in cells]
        target_occs = gc.merge_occurrences(all_results, target)
        path_occs, cell_results = {}, {}
        for source, per in tiles.items():
            if source is None:
                continue
            mine = [per[c] for c in cells if c in per]
            path_occs[source] = gc.merge_occurrences(mine, source)
            cell_results[source] = {c: per[c] for c in cells if c in per}
        regions.append(gc.region_columns(i, r["start"], r["end"], target, target_occs, observations, path_occs,
                                         cell_results, insertions=spec["options"]["insertions"],
                                         binding_order=spec.get("binding_order"),
                                         repeat_columns=spec["options"].get("repeat_columns", "exclude")))
    plan = gc.stage_plan(regions, [o.id for o in observations],
                         carrier_features=spec["options"]["carrier_features"],
                         carrier_min_samples=spec["options"]["carrier_min_samples"])
    return regions, plan


def _modes(spec, features):
    return [spec["regions"][f.region]["mode"] for f in features]


def _windows(spec, features, oids, read_ids=None):
    """RegionViewports of the observations (in order) over ``features``, and their graph sources."""
    from models.requests import FrameBlock, RegionViewport
    byid = {o["id"]: o for o in spec["observations"]}
    views, sources = [], {}
    for oid in oids:
        o = byid[oid]
        blocks = gc.feature_blocks(features, oid)
        if not blocks:
            continue
        lo = min(b["genomic"][0] for b in blocks)
        hi = max(b["genomic"][1] for b in blocks)
        start, end = max(0, lo - WINDOW_PAD_BP), hi + WINDOW_PAD_BP
        if read_ids is not None:
            # Explicit refinement parent membership is ALWAYS exact and already passed stage 1
            # observation predicates (Round 35 H4: prevents ordinary alias expansion across parents).
            ids = read_ids.get(oid)
            exact = True
            fg = None
            us = None
        else:
            ids = o.get("read_ids")
            exact = bool(o.get("exact_read_ids", False))
            fg = o.get("filter_groups")
            us = o.get("union_scopes")
        common = dict(dataset_id=o["dataset_id"], result_key=oid, start=start, end=end, read_ids=ids,
                      exact_read_ids=exact, filter_groups=fg, union_scopes=us,
                      strand=o.get("strand"), wraps_origin=False,
                      blocks=[FrameBlock(feature=b["feature"], frame=b["frame"], genomic=b["genomic"],
                                         reverse=b["reverse"]) for b in blocks])
        if o["kind"] == "graph":
            views.append(RegionViewport(chrom=o["contig"], **common))
            sources[oid] = GraphSource(o["dataset_id"], o["binding"], o["contig"])
        else:
            views.append(RegionViewport(chrom=o["chrom"], genome=o.get("genome"), lift_hap=o.get("lift_hap"), **common))
    return views, sources


def _request(spec, features, views, settings: dict):
    from models.requests import PeakRegion, RegionClusterRequest
    modes = settings.get("peak_modes") or _modes(spec, features)
    return RegionClusterRequest(
        viewports=views, peak_regions=[PeakRegion(start=0, end=f.length, mode=m) for f, m in zip(features, modes)],
        sample_positions=[list(f.samples) for f in features], method=settings["method"], k=settings["k"],
        max_reads=settings.get("max_reads"), sample_seed=settings.get("sample_seed"),
        subnucleosomal_threshold=settings["subnucleosomal_threshold"],
        accessibility_threshold=settings["accessibility_threshold"],
        cluster_feature_rules=settings.get("cluster_feature_rules") or [], resolution=settings.get("resolution", 1.0),
        balance_windows=settings.get("balance_windows", True), dataset_ids=sorted({v.dataset_id for v in views}),
        feature_geometry="crop",
        exclude_read_ids_by_view={o["id"]: list(o["exclude_read_ids"]) for o in spec["observations"]
                                  if o.get("exclude_read_ids") and any(v.result_key == o["id"] for v in views)} or None)


def _settings_of(body: dict) -> dict:
    from services.cluster_assignment import check_cluster_method
    method = str(body.get("method") or "kmeans")
    check_cluster_method(method)
    k = body.get("k", 4)
    if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= 50:
        raise GraphRunError("k must be 1–50")
    max_reads = body.get("max_reads")
    if max_reads is not None and (not isinstance(max_reads, int) or isinstance(max_reads, bool) or max_reads < 1):
        raise GraphRunError("max_reads must be a positive integer")
    return dict(method=method, k=k, max_reads=max_reads, sample_seed=body.get("sample_seed"),
                subnucleosomal_threshold=int(body.get("subnucleosomal_threshold", 90)),
                accessibility_threshold=float(body.get("accessibility_threshold", 0.5)),
                cluster_feature_rules=body.get("cluster_feature_rules") or [],
                resolution=float(body.get("resolution", 1.0)), balance_windows=bool(body.get("balance_windows", True)))


def observation_snapshot(state, spec) -> dict:
    """What determines an observation's rows and values besides the run's settings (§3.5, review G5): its dataset's
    files and lift identity (revision), its cohort settings (lifted) and the loader options. A durable model is only
    assigned while these are unchanged."""
    from services.graph_panel.reads import _settings, dataset_revision
    from services.read_quality_filters import active_quality_filters
    from services.signal_evidence import active_signal_filters
    signal = active_signal_filters()
    # (signal read filters only when any is on, so snapshots made without them keep their digest)
    opts = {**_loader_options(state), "quality_filters": repr(active_quality_filters(state)),
            **({"signal_filters": signal} if any(signal.values()) else {})}
    out = {}
    for o in spec["observations"]:
        ds = state.datasets.get(o["dataset_id"])
        lifted = ds is not None and getattr(ds, "live_lift", None) is not None
        out[o["id"]] = {"dataset_revision": dataset_revision(ds) if ds is not None else None,
                        "cohort": _settings(ds).as_dict() if lifted else None, "loader": opts}
    return out


def _digest(spec, features, oids, settings, observed=None, stage=None) -> str:
    """The stage's geometry, extraction settings, its observations' snapshots, run options, and which stage it is
    (stage, carrier set, parent and its model): a reconstruction must match it exactly, and a model never serves
    another stage or parent."""
    snap = {k: settings.get(k) for k in ("method", "subnucleosomal_threshold", "accessibility_threshold",
                                         "cluster_feature_rules", "k", "resolution", "balance_windows")}
    payload = [gc.geometry_digest(features, oids), snap, _modes(spec, features), spec["target"],
               {o: (observed or {}).get(o) for o in oids}, spec.get("options"), stage]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


# ── Runs ────────────────────────────────────────────────────────────────────

def _run_digest(spec, plan, refinements_stages) -> str:
    """The whole run's geometry: its regions, carrier sets and every refinement stage's digest (backfill review B8: a
    model fitted on other regions, or with its refinements stripped, is refused on assignment)."""
    payload = [[[r["start"], r["end"], r["mode"]] for r in spec["regions"]],
               [[list(cs["carriers"]), [f.public() for f in cs["features"]]] for cs in plan.carrier_sets],
               sorted(str(st.get("digest")) for st in refinements_stages)]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _label_key(label) -> tuple:
    return tuple(int(x) for x in str(label).split("."))


def _canonical_numbers(v):
    """Integral floats as integers, as the browser's JSON.stringify writes them (0.0 -> 0): a model fitted here and
    the same model sent back by the browser hash alike (backfill review B1)."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, list):
        return [_canonical_numbers(x) for x in v]
    if isinstance(v, dict):
        return {k: _canonical_numbers(x) for k, x in v.items()}
    return v


def _model_hash(model) -> str:
    # As the model travels (JSON: integer label keys become strings, which sort differently; integral floats lose
    # their ".0"), so a fitted model and the same model sent back by the browser hash alike.
    wire = _canonical_numbers(json.loads(json.dumps(model, default=str)))
    return hashlib.sha256(json.dumps(wire, sort_keys=True).encode()).hexdigest()


def _echoes(out) -> dict:
    """Rows the engine echoed (a folded molecule fitted on another path): ``{(obs, own aid): (winning obs, its aid)}``."""
    return {(oid, aid): (tuple(src) if isinstance(src, list) else (src, aid))
            for oid, res in out["results"].items() for aid, src in (res.get("echoed") or {}).items()}


def _refine(state, spec, plan, labels, settings, observed, cache, sets_from, echoes, fitted=None, *, nb_snapshot=None):
    """Stage 2 (§2.6 refineWithinCarriers): for each carrier set in order, each current cluster's carriers are
    subclustered on the set's features (fit), or assigned with that (set, parent)'s model (``fitted``: the run's
    stages). Echoed rows (a folded molecule fitted on another path) never enter; non-carriers keep their labels.
    Returns ``(stages, refinements, every label seen)``."""
    from services.correspondence_clustering import run as engine
    stages, refinements, seen = [], [], set()
    by_key = {(st.get("set"), str(st.get("parent"))): st for st in (fitted or ())}
    for z, cs in enumerate(plan.carrier_sets):
        if z < sets_from:
            continue
        carriers = [c for c in cs["carriers"] if c in labels]
        parents = sorted({lab for c in carriers for lab in labels[c].values()}, key=_label_key)
        for parent in parents:
            st = by_key.get((z, parent)) if fitted is not None else None
            if fitted is not None:
                if st is None:
                    continue   # no refinement of this parent was fitted: its rows keep the parent label
                allowed = list(st.get("carriers") or [])
                if not set(allowed) <= set(cs["carriers"]):
                    raise GraphRunError("settings or geometry changed: cluster again", "stale_model", 409)
                if st.get("digest") != _digest(spec, cs["features"], allowed, settings, observed,
                                               [2, z, parent, _model_hash(st.get("model"))]):
                    raise GraphRunError("settings or geometry changed: cluster again", "stale_model", 409)
                pool = allowed
            else:
                pool = carriers
            ids = {c: sorted(aid for aid, lab in labels.get(c, {}).items() if lab == parent and (c, aid) not in echoes)
                   for c in pool}
            ids = {c: v for c, v in ids.items() if v}
            if fitted is None and sum(len(v) for v in ids.values()) < 2:
                continue
            if not ids:
                continue
            views2, sources2 = _windows(spec, cs["features"], sorted(ids), read_ids=ids)
            if not views2:
                continue
            req2 = _request(spec, cs["features"], views2, settings)
            try:
                from services.correspondence_clustering import using_notebook_filters_override
                with using_notebook_filters_override(nb_snapshot):
                    out2 = engine(state, req2, sources=sources2, row_cache=cache,
                                  **({"model": st.get("model") or {}} if st is not None else {}))
            except ValueError as exc:
                if fitted is not None:
                    raise GraphRunError(str(exc), "stale_model", 409) from None
                refinements.append({"set": z, "parent": parent, "skipped": str(exc)})
                continue
            subs = {(oid, aid): int(sub) for oid, res in out2["results"].items() for aid, sub in res["assignments"].items()
                    if labels.get(oid, {}).get(aid) == parent and int(sub) >= 0}
            model = out2.get("model") or {}
            if fitted is None and (len(subs) < 2 or not model.get("peak_widths")
                                   or not (model.get("centroids") or model.get("cluster_patterns"))):
                # Fewer than two covering rows (or no model): nothing to refine; they keep the parent label.
                refinements.append({"set": z, "parent": parent, "skipped": "fewer than two rows cover the features"})
                continue
            for (oid, aid), sub in subs.items():
                labels[oid][aid] = f"{parent}.{sub}"
                seen.add(f"{parent}.{sub}")
            if fitted is None:
                # Every label the stage's model can give (C<parent>.<k>), used in the fit or not, gets an id, so a
                # carrier assigned later to an unused centre keeps it (backfill review B4).
                for k in list((model.get("centroids") or {}).keys()) + list((model.get("cluster_patterns") or {}).keys()):
                    try:
                        seen.add(f"{parent}.{int(k)}")
                    except (TypeError, ValueError):
                        pass
                # The set's every carrier (not only the paths with rows in this parent in the fit's sample): a
                # carrier whose rows reach this parent later (a pan, rows over the fit's cap) is refined too.
                every = list(cs["carriers"])
                stages.append({"stage": 2, "set": z, "parent": parent, "carriers": every,
                               "features": [f.public() for f in cs["features"]],
                               "samples": [list(f.samples) for f in cs["features"]], "model": model,
                               "digest": _digest(spec, cs["features"], every, settings, observed,
                                                 [2, z, parent, _model_hash(model)])})
                refinements.append({"set": z, "parent": parent, "rows": len(subs)})
    # A folded molecule echoed onto another path takes its winning row's final label.
    for (oid, aid), src in echoes.items():
        src, src_aid = (src, aid) if isinstance(src, str) else src
        if src_aid in labels.get(src, {}) and oid in labels:
            labels[oid][aid] = labels[src][src_aid]
    return stages, refinements, seen


NOT_CARRIER = -2


def _filter_observation_rows(state, ob: dict, rows: list[dict], *, nb_snapshot=None) -> list[dict]:
    """Apply an observation's complete read scope (``read_ids``, ``exact_read_ids``,
    ``filter_groups``, ``union_scopes``, ``exclude_read_ids``), active server-side notebook
    filter (Round 37 H5 / Round 41 H9), and strand filter identically to correspondence fitting (Round 35 H3 & M4)."""
    from services.analysis_query import notebook_read_filters
    from services.read_selection import compile_scope_predicate, read_matches_compiled_scope
    from services.read_strand import filter_reads_by_strand, strand_calls
    nb_map = nb_snapshot if nb_snapshot is not None else notebook_read_filters()
    nb_ids = nb_map.get(ob["dataset_id"])
    eff_fg = list(ob["filter_groups"]) if ob.get("filter_groups") is not None else None
    if nb_ids is not None:
        eff_fg = [*(eff_fg or ()), [str(x) for x in nb_ids if x]]
    scope_dict = {
        "read_ids": ob.get("read_ids"),
        "exact_read_ids": bool(ob.get("exact_read_ids", False)),
        "filter_groups": eff_fg,
        "union_scopes": ob.get("union_scopes"),
        "exclude_read_ids": ob.get("exclude_read_ids"),
    }
    if any(scope_dict[k] is not None for k in ("read_ids", "filter_groups", "union_scopes", "exclude_read_ids")):
        compiled = compile_scope_predicate(scope_dict)
        rows = [r for r in rows if read_matches_compiled_scope(r, compiled)]
    if ob.get("strand"):
        rows = filter_reads_by_strand(rows, ob["strand"], strand_calls(state, ob["dataset_id"]))
    return rows


def _not_carrier_labels(state, spec, regions, oid: str, cache: dict, labelled: frozenset = frozenset(), *, nb_snapshot=None) -> dict:
    """A non-carrier's rows at the regions, labelled "not a carrier" (-2; DESIGN_GRAPH_PRIMARY §2.6 item 4; graph
    features): a run with no shared feature fits its carriers only, and the other observations' rows that cover the
    regions where their own path runs (the target walk they carry there) are shown as not carrying the regions'
    sequence, not as unlabelled. Their read scope and strand apply, as a fit's would."""
    ob = next(o for o in spec["observations"] if o["id"] == oid)
    out: Optional[dict] = None
    for rc in regions:
        carried = rc.carried.get(oid) or {}
        if not carried:
            continue
        mine: dict = {}
        if ob["kind"] == "graph":
            gs = [g for g, _rev in carried.values()]
            rows, _desc = graph_window_rows(state, GraphSource(ob["dataset_id"], ob["binding"], ob["contig"]),
                                            min(gs), max(gs) + 1, cache)
        else:
            from contextlib import nullcontext
            from services.analysis_query import AnalysisReadQuery
            from services.working_sets import (
                excluding_read_ids,
                preserving_conjunctive_filter_groups,
                preserving_structured_read_scope,
            )
            from services.read_selection import with_graph_record_keys
            query = AnalysisReadQuery.from_request(
                state, chrom=ob["chrom"], start=rc.start, end=rc.end, dataset_ids=[ob["dataset_id"]], capability="clustering",
                notebook_scope=True,
                notebook_filters_override=nb_snapshot,
                include_methylation=bool(ob.get("strand")), include_layers=False,
                **({"lift_hap_by_dataset": {ob["dataset_id"]: ob["lift_hap"]}} if ob.get("lift_hap") else {}))
            ob_union = ob.get("union_scopes")
            ob_fg = ob.get("filter_groups")
            ob_exact = bool(ob.get("exact_read_ids", False))
            ob_rids = ob.get("read_ids")
            nb_ids = query.notebook_read_ids_for_dataset(ob["dataset_id"])
            eff_ob_fg = list(ob_fg) if ob_fg is not None else None
            if nb_ids is not None:
                eff_ob_fg = [*(eff_ob_fg or ()), [str(x) for x in nb_ids if x]]
            ob_excl = with_graph_record_keys(list(ob["exclude_read_ids"])) if ob.get("exclude_read_ids") else None
            if ob_union is not None or (eff_ob_fg is not None and nb_ids is not None):
                ob_scope_dict = {
                    "union_scopes": ob_union,
                    "read_ids": ob_rids,
                    "exact_read_ids": ob_exact,
                    "filter_groups": eff_ob_fg,
                    "exclude_read_ids": list(ob["exclude_read_ids"]) if ob.get("exclude_read_ids") else None,
                }
                with excluding_read_ids(ob_excl), preserving_structured_read_scope(ob_scope_dict):
                    rows = query.build_working_set(
                        state, ob["dataset_id"], read_ids=None, exact_read_ids=False, strand=ob.get("strand"),
                        ignore_query_read_ids=True,
                    ).reads
            else:
                with (
                    excluding_read_ids(ob_excl),
                    preserving_conjunctive_filter_groups(eff_ob_fg) if eff_ob_fg is not None else nullcontext(),
                ):
                    rows = query.build_working_set(
                        state, ob["dataset_id"], read_ids=ob_rids, exact_read_ids=ob_exact, strand=ob.get("strand"),
                    ).reads
        rows = _filter_observation_rows(state, ob, rows, nb_snapshot=nb_snapshot)
        from services.lift.cohort import record_key
        from services.read_selection import read_body_spans
        gs = [g for g, _rev in carried.values()] if ob["kind"] == "graph" else [rc.start + u for u in carried]
        lo_g = min(gs) - (min(gs) if ob["kind"] == "graph" else rc.start)
        hi_g = max(gs) - (min(gs) if ob["kind"] == "graph" else rc.start) + 1
        for r in rows:
            rid = r.get("analysis_id") or r["id"]
            # A record a fitted observation labelled (a folded molecule's other path) keeps its label; a read that
            # does not cover the region's columns on its path is not judged (agy review, group B).
            if (record_key(rid) or rid) in labelled:
                continue
            if not any(s0 <= lo_g and s1 >= hi_g for s0, s1 in read_body_spans(r)):
                continue
            mine[rid] = NOT_CARRIER
        # A read is judged on every region it is asked about, as the fit's coverage rule (agy, follow-ups).
        out = mine if out is None else {rid: lab for rid, lab in out.items() if rid in mine}
    return out or {}


def _unfitted_sequence(regions, plan, oid: str) -> Optional[str]:
    """Why a participant outside every carrier set is still not provably "not a carrier" (None: it is): it carries
    carrier-only sequence of the regions the plan dropped (too few sampled positions), or its lack of the fitted
    sequence is not proven (repeated or unresolved columns on its path, or an unresolved target walk). Graph
    follow-ups, Codex review of group B: non-carriage is judged from the regions' complete sequence evidence, before
    features are dropped."""
    pset = set(plan.participants)
    for rc in regions:
        report = rc.report
        if (report.get("repeats", {}).get(oid) or report.get("unresolved", {}).get(oid)
                or report.get("target_unresolved") or report.get("target_repeats")):
            return "its sequence in these regions is repeated or unresolved on this path"
        for f in [*rc.target_features(plan.participants), *rc.features]:
            if f.kind == "target" or oid not in f.blocks:
                continue
            if set(f.blocks) & pset != pset:
                return "carries only path-specific sequence of these regions too short to cluster (see dropped features)"
    return None


JUNCTION_PAD_BP = 2_000


def _absent_path_labels(state, spec, tiles, regions, oid: str, cache: dict, labelled: frozenset = frozenset(), *, nb_snapshot=None) -> dict:
    """A path proven to lack every region of the run (a deletion: the plan's 'absent', nothing unresolved or
    repeated) is not a carrier of their sequence (§2.6 "windows with no blocks"; graph features audit): its reads that
    span the deletion's junction on its own path are labelled -2. The junction is the nearest target base it carries
    on each side of the region, adjacent on its path (a replacement bubble walking other nodes is not a deletion);
    flanks are looked for up to JUNCTION_PAD_BP away. A path whose lack is unresolved is only left out."""
    ob = next(o for o in spec["observations"] if o["id"] == oid)
    if ob["kind"] != "graph":
        return {}
    lacking = [i for i, rc in enumerate(regions) if not rc.carried.get(oid)]
    if len(lacking) != len(regions) or any(
            not regions[i].report.get("absent", {}).get(oid) or regions[i].report.get("unresolved", {}).get(oid)
            or regions[i].report.get("repeats", {}).get(oid) or regions[i].report.get("target_unresolved")
            or regions[i].report.get("target_repeats") for i in lacking):
        return {}
    from services.lift.cohort import record_key
    from services.read_selection import read_body_spans, read_matches_id_filter, with_graph_record_keys
    from services.read_strand import filter_reads_by_strand, strand_calls
    target = spec["target"]
    out: Optional[dict] = None
    # Every region must be a proven plain deletion on this path, and a read is labelled only when it spans every
    # region's junction: one region that is not (a replacement bubble, no flank found) leaves the path unlabelled
    # (agy review of the group B fix, follow-ups).
    for i in lacking:
        r = spec["regions"][i]
        span = _junction_span(r, spec.get("target_size"))
        if span is None:
            return {}
        a, b = span
        cells = sorted(set(gc.cells_for(a, b)))
        results = [res for per in tiles.values() for c, res in per.items() if c in cells]
        per = tiles.get(ob["binding"]) or {}
        rc = gc.region_columns(i, a, b, target, gc.merge_occurrences(results, target), [gc.Observation(oid, ob["binding"])],
                               {ob["binding"]: gc.merge_occurrences([per[c] for c in cells if c in per], ob["binding"])},
                               {ob["binding"]: {c: per[c] for c in cells if c in per}}, insertions=False)
        carried = rc.carried.get(oid) or {}
        left = [u for u in carried if a + u < r["start"]]
        right = [u for u in carried if a + u >= r["end"]]
        if not left or not right:
            return {}
        g0, g1 = carried[max(left)][0], carried[min(right)][0]
        if abs(g1 - g0) != 1:
            return {}   # not a plain deletion on this path
        # Every target base between the two flanks is proven absent on the path (a flank repeated elsewhere on it
        # is left out of ``carried``, so adjacent path positions alone prove nothing).
        g_lo, g_hi = a + max(left) + 1, a + min(right)
        gap = gc.region_columns(i, g_lo, g_hi, target, gc.merge_occurrences(results, target),
                                [gc.Observation(oid, ob["binding"])],
                                {ob["binding"]: gc.merge_occurrences([per[c] for c in cells if c in per], ob["binding"])},
                                {ob["binding"]: {c: per[c] for c in cells if c in per}}, insertions=False)
        if (gap.carried.get(oid) or gap.report.get("repeats", {}).get(oid) or gap.report.get("unresolved", {}).get(oid)
                or gap.report.get("target_unresolved") or gap.report.get("target_repeats")
                or gap.report.get("absent", {}).get(oid) != g_hi - g_lo):
            return {}
        lo, hi = min(g0, g1), max(g0, g1)
        rows, _desc = graph_window_rows(state, GraphSource(ob["dataset_id"], ob["binding"], ob["contig"]), lo, hi + 1, cache)
        rows = _filter_observation_rows(state, ob, rows, nb_snapshot=nb_snapshot)
        mine = {}
        for x in rows:
            rid = x.get("analysis_id") or x["id"]
            if (record_key(rid) or rid) in labelled:
                continue
            if any(s0 <= 0 and s1 >= hi - lo + 1 for s0, s1 in read_body_spans(x)):
                mine[rid] = NOT_CARRIER
        out = mine if out is None else {rid: lab for rid, lab in out.items() if rid in mine}
    return out or {}


def _first_stage(plan):
    """Stage 1's features and observations: the shared features over every participant; a run with no shared
    feature (§2.6 item 4) fits its first carrier set's carriers on that set's features instead (the other
    observations carry none of them: "not a carrier", unlabelled)."""
    if plan.shared:
        return plan.shared, plan.participants, 0
    if not plan.carrier_sets:
        raise GraphRunError("The regions have no position the paths carry: choose regions on the graph's shared sequence")
    cs = plan.carrier_sets[0]
    return cs["features"], list(cs["carriers"]), 1


def run(state, reg, body: dict, tiles: dict, spec: Optional[dict] = None) -> dict:
    """Fit a graph run (stage 1, then refinements within carriers) and return per-observation labels, the staged
    model and the columns report."""
    from services.analysis_query import notebook_read_filters
    from services.correspondence_clustering import run as engine
    t0 = time.perf_counter()
    # Snapshot server-side notebook read filters once at entry so stage 1, refinements, and
    # non-carrier/absent-path helpers all evaluate one consistent cohort (Round 41 H9).
    nb_snapshot = {str(k): list(v) for k, v in notebook_read_filters().items()}
    spec = spec or parse(state, reg, body)
    settings = _settings_of(body)
    regions, plan = build_geometry(spec, tiles)
    observed = observation_snapshot(state, spec)
    t_cols = time.perf_counter()
    cache: dict = {}
    first, oids, sets_from = _first_stage(plan)
    views, sources = _windows(spec, first, oids)
    req = _request(spec, first, views, settings)
    covering: dict = {}
    from services.correspondence_clustering import using_notebook_filters_override
    with using_notebook_filters_override(nb_snapshot):
        out1 = engine(state, req, sources=sources, row_cache=cache, covering_out=covering)
    stage1 = {oid: {aid: str(label) for aid, label in res["assignments"].items()} for oid, res in out1["results"].items()}
    labels = copy.deepcopy(stage1)
    model1 = out1.get("model")
    stages = [{"stage": 1, "observations": oids, "features": [f.public() for f in first],
               "samples": [list(f.samples) for f in first], "model": model1,
               "digest": _digest(spec, first, oids, settings, observed, [1, 0 if sets_from else None, None, _model_hash(model1)]),
               **({"set": 0} if sets_from else {})}]
    refinements, seen = [], set()
    if plan.carrier_sets and spec["options"]["carrier_features"] == "refine":
        more, refinements, seen = _refine(state, spec, plan, labels, settings, observed, cache, sets_from, _echoes(out1),
                                          nb_snapshot=nb_snapshot)
        stages.extend(more)
    stages[0]["run"] = _run_digest(spec, plan, stages[1:])
    # Integer ids: stage-1 labels keep theirs; refined labels follow in order, named C<parent>.<j>.
    # (Every label the stage-1 model can give, used or not, keeps its id; every intermediate refined label too.)
    model_ids = {int(k) for k in ((model1 or {}).get("centroids") or {})} | {int(k) for k in ((model1 or {}).get("cluster_patterns") or {})}
    base_ids = sorted({int(lab) for per in stage1.values() for lab in per.values()} | model_ids)
    nxt = (max(base_ids) + 1) if base_ids else 0
    label_ids, names = {}, {}
    every = ({lab for per in labels.values() for lab in per.values()} | {lab for per in stage1.values() for lab in per.values()}
             | seen | {str(i) for i in base_ids})
    for lab in sorted(every, key=_label_key):
        if "." not in lab:
            label_ids[lab] = int(lab)
        else:
            label_ids[lab] = nxt
            names[nxt] = "C" + lab
            nxt += 1
    from services.lift.cohort import record_key
    # Every record a fitted observation covers, sampled into the fit or not (max_reads): assignment labels it, so the
    # fit never gives its folded molecule -2 on another path (agy review of the group B fix, follow-ups).
    labelled = frozenset((record_key(x) or x) for per in labels.values() for x in per) | frozenset(
        (record_key(x) or x) for ids in covering.values() for x in ids)
    results = {}
    for o in spec["observations"]:
        oid = o["id"]
        r1 = out1["results"].get(oid)
        if r1 is None:
            # A run with no shared feature fits its first carrier set's carriers only: the others carry none of
            # its features ("not a carrier"), whatever reads they have.
            # Not a carrier: it carries no feature of any carrier set (one that carries a later set's sequence is not
            # fitted in this run, and is not labelled "not a carrier" either; Codex review, group B).
            later = bool(sets_from and oid not in oids and any(oid in cs["carriers"] for cs in plan.carrier_sets))
            # Nor is one that carries dropped path-specific sequence, or whose lack is not proven (Codex, follow-ups).
            unfitted = (_unfitted_sequence(regions, plan, oid)
                        if sets_from and oid not in oids and oid not in plan.left_out and not later else None)
            not_carrier = bool(sets_from and oid not in oids and oid not in plan.left_out and not later and not unfitted)
            why = plan.left_out.get(oid) or ("not a carrier of the regions' sequence" if not_carrier
                                             else "carries only other path-specific sequence of these regions: choose "
                                                  "its regions alone to cluster it" if later
                                             else unfitted or "no reads cover the regions")
            absent = (oid in plan.left_out and plan.left_out[oid].startswith("no columns")
                      and _absent_path_labels(state, spec, tiles, regions, oid, cache, labelled, nb_snapshot=nb_snapshot))
            if absent:
                results[oid] = {"assignments": absent, "left_out": "not a carrier of the regions' sequence (it lacks it)",
                                "not_carrier": True, "cluster_counts": {NOT_CARRIER: len(absent)}}
                continue
            if not_carrier:
                marked = _not_carrier_labels(state, spec, regions, oid, cache, labelled, nb_snapshot=nb_snapshot)
                results[oid] = {"assignments": marked, "left_out": why, "not_carrier": True,
                                "cluster_counts": {NOT_CARRIER: len(marked)} if marked else {}}
            else:
                results[oid] = {"assignments": {}, "left_out": why}
            continue
        final = {aid: label_ids[lab] for aid, lab in labels.get(oid, {}).items()}
        results[oid] = {**{k: v for k, v in r1.items() if k != "assignments"}, "assignments": final,
                        "stage1": {aid: int(lab) for aid, lab in stage1.get(oid, {}).items()},
                        "cluster_counts": dict(Counter(final.values()))}
    report = {"regions": [{"start": r["start"], "end": r["end"], "mode": r["mode"]} for r in spec["regions"]],
              "shared": [f.public() for f in plan.shared],
              "carrier_sets": [{"carriers": cs["carriers"], "features": [f.public() for f in cs["features"]]}
                               for cs in plan.carrier_sets],
              "left_out": plan.left_out, "refinements": refinements, **plan.report}
    return {"results": results, "label_ids": label_ids, "names": {str(k): v for k, v in names.items()},
            "stages": stages, "columns": report, "observations": [o["id"] for o in spec["observations"]],
            "window_separation_nmi": out1.get("window_separation_nmi"), "joint_cohort": out1.get("joint_cohort"),
            "matched": out1.get("matched"), "settings": settings, "sample_seed": out1.get("sample_seed"),
            "revisions": dict(reg.revisions), "target": spec["target"], "options": spec["options"],
            "timings": {"columns_ms": round((t_cols - t0) * 1000, 1),
                        "total_ms": round((time.perf_counter() - t0) * 1000, 1)}}


def assign(state, reg, body: dict, tiles: dict, spec: Optional[dict] = None) -> dict:
    """Dynamic assignment with a run's staged model (§3.5): the persisted geometry (rebuilt from the tiles and
    checked against each stage's digest), the run's settings snapshot, stage 1 on the shared features, then each
    refinement on its carrier set's features for the carriers of its parent cluster only."""
    from services.analysis_query import notebook_read_filters
    from services.correspondence_clustering import run as engine
    nb_snapshot = {str(k): list(v) for k, v in notebook_read_filters().items()}
    spec = spec or parse(state, reg, body)
    run_def = body.get("run")
    if not isinstance(run_def, dict) or not isinstance(run_def.get("stages"), list) or not run_def["stages"]:
        raise GraphRunError("run must carry the staged model")
    if run_def.get("revisions") != dict(reg.revisions):
        raise GraphRunError("settings or geometry changed: cluster again (the graph package changed)", "stale_model", 409)
    settings = run_def.get("settings")
    if not isinstance(settings, dict):
        raise GraphRunError("run.settings is missing")
    # Every eligible row is assigned (no sample cap): rows the fit's cap left out get labels too.
    settings = {**_settings_of(settings), "max_reads": None}
    regions, plan = build_geometry(spec, tiles)
    observed = observation_snapshot(state, spec)
    cache: dict = {}
    s1 = run_def["stages"][0]
    first, oids, sets_from = _first_stage(plan)
    if s1.get("digest") != _digest(spec, first, oids, settings, observed,
                                   [1, 0 if sets_from else None, None, _model_hash(s1.get("model"))]) \
            or s1.get("observations") != oids:
        raise GraphRunError("settings or geometry changed: cluster again", "stale_model", 409)
    if "run" in s1 and s1.get("run") != _run_digest(spec, plan, [st for st in run_def["stages"][1:] if isinstance(st, dict)]):
        raise GraphRunError("settings or geometry changed: cluster again", "stale_model", 409)
    views, sources = _windows(spec, first, oids)
    from services.correspondence_clustering import using_notebook_filters_override
    with using_notebook_filters_override(nb_snapshot):
        out1 = engine(state, _request(spec, first, views, settings), sources=sources, row_cache=cache,
                      model=s1.get("model") or {})
    labels = {oid: {aid: str(label) for aid, label in res["assignments"].items()} for oid, res in out1["results"].items()}
    _refine(state, spec, plan, labels, settings, observed, cache, sets_from, _echoes(out1),
            fitted=[st for st in run_def["stages"][1:] if isinstance(st, dict)], nb_snapshot=nb_snapshot)
    table = {str(k): int(v) for k, v in (run_def.get("label_ids") or {}).items()}
    from services.lift.cohort import record_key
    labelled = frozenset((record_key(x) or x) for per in labels.values() for x in per)
    results = {}
    for o in spec["observations"]:
        if o["id"] in plan.left_out and plan.left_out[o["id"]].startswith("no columns"):
            absent = _absent_path_labels(state, spec, tiles, regions, o["id"], cache, labelled, nb_snapshot=nb_snapshot)
            if absent:
                results[o["id"]] = {"assignments": absent, "not_carrier": True}
                continue
        if (sets_from and o["id"] not in oids and o["id"] not in plan.left_out and o["id"] not in labels
                and not any(o["id"] in cs["carriers"] for cs in plan.carrier_sets)
                and not _unfitted_sequence(regions, plan, o["id"])):
            # Not a carrier (no shared feature): its rows at the regions, as the fit labelled them.
            results[o["id"]] = {"assignments": _not_carrier_labels(state, spec, regions, o["id"], cache, labelled, nb_snapshot=nb_snapshot), "not_carrier": True}
            continue
        per = labels.get(o["id"], {})
        # A refined label the fit never produced cannot be named: the read keeps its parent cluster.
        results[o["id"]] = {"assignments": {aid: table.get(lab, table.get(lab.rsplit(".", 1)[0], -1) if "." in lab else int(lab))
                                            for aid, lab in per.items()}}
    return {"results": results, "observations": [o["id"] for o in spec["observations"]]}


async def handle(state, reg, body: dict, *, mode: str = "fit") -> dict:
    """The route's work: tiles on the event loop (the helper pool), the fit or assignment in a worker thread."""
    spec = parse(state, reg, body)
    sources, cells = needed_tiles(spec, junctions=True)
    started = time.perf_counter()
    tiles = await fetch_tiles(reg, spec["target"], sources, cells)
    tiles_ms = round((time.perf_counter() - started) * 1000, 1)
    fn = run if mode == "fit" else assign
    out = await asyncio.to_thread(fn, state, reg, body, tiles, spec)
    out.setdefault("timings", {})["tiles_ms"] = tiles_ms
    return out
