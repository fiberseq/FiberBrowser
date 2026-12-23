"""Cluster refill (3.1.4): every working-set read assigned to a stored fit, with a distance cutoff, through the
existing /api/assign_to_clusters path and the read track's read filters (Min footprints, Max gap) applied first."""
from __future__ import annotations

import pytest

from realpath_helpers import DEMO_BAM, state_client
from services.dynamic_clustering import (
    DEFAULT_REFILL_MAX_DISTANCE, UNASSIGNED_CLUSTER_ID, assign_reads_to_centroids, assign_reads_to_cluster_patterns,
    check_max_distance, pattern_distance,
)

Q = "chrom=chr19&start=47514500&end=47518500"


def _read(rid, intervals):
    return {"id": rid, "intervals": intervals}


def test_centroid_cutoff_leaves_far_reads_unassigned():
    peaks = [[0, 30]]
    centroids = {0: [1.0, 1.0, 1.0], 1: [0.8, 1.0, 1.0]}   # both clusters accessible over the peak
    reads = [_read("acc", [[0, 30, 20]]), _read("nuc", [[0, 30, 100]])]
    kw = dict(region_start=0, subnucleosomal_threshold=90, overlap_mode="aggressive")
    near = assign_reads_to_centroids(reads, peaks, centroids, [3], **kw)
    assert near["assignments"] == {"acc": 0, "nuc": 1}          # no cutoff: the nearest, however far
    cut = assign_reads_to_centroids(reads, peaks, centroids, [3], max_distance=DEFAULT_REFILL_MAX_DISTANCE, **kw)
    assert cut["assignments"] == {"acc": 0, "nuc": UNASSIGNED_CLUSTER_ID}
    assert cut["cluster_counts"] == {0: 1, UNASSIGNED_CLUSTER_ID: 1}
    # 1 keeps every read.
    assert assign_reads_to_centroids(reads, peaks, centroids, [3], max_distance=1, **kw)["assignments"] == near["assignments"]


def test_pattern_cutoff_is_the_share_of_differing_peaks():
    reads = [_read("open_both", [[0, 100, 20]]), _read("closed_both", [[0, 100, 100]]), _read("half", [[0, 50, 20], [50, 100, 100]])]
    kw = dict(subnucleosomal_threshold=90, accessibility_threshold=0.5)
    patterns = {"1": [1, 1]}
    none = assign_reads_to_cluster_patterns(reads, [[10, 30], [60, 80]], patterns, **kw)
    assert none["assignments"] == {"open_both": 1, "closed_both": 1, "half": 1}
    cut = assign_reads_to_cluster_patterns(reads, [[10, 30], [60, 80]], patterns, max_distance=0.5, **kw)
    assert cut["assignments"] == {"open_both": 1, "closed_both": UNASSIGNED_CLUSTER_ID, "half": 1}   # half: 0.5 is kept
    assert pattern_distance((0, 1), (1, 1)) == 0.5
    assert pattern_distance((0, 1), (1, 1), (0, 20)) == 0.0   # an uncovered peak doesn't count


def test_max_distance_is_checked():
    assert check_max_distance(None) is None
    assert check_max_distance(1) is None
    assert check_max_distance(0.25) == 0.25
    for bad in (-0.1, 1.5, float("nan")):
        with pytest.raises(ValueError):
            check_max_distance(bad)


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_refill_assigns_the_whole_filtered_working_set(standalone_app):
    """Fit on 150 reads; the refill pass (assign_to_clusters with max_distance) labels every read in view that the
    read track keeps, under Min footprints and Max gap, and counts them; publish=False changes nothing stored."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        fit = client.post(f"/api/cluster_all?{Q}&min_footprints=0", json={
            "dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "kmeans", "max_reads": 150, "sample_seed": "t"}).json()
        fitted = fit["results"]["demo"]["assignments"]
        assert 0 < len(fitted) <= 150
        body = {"dataset_ids": ["demo"], "peak_regions": fit["peak_regions"], "cluster_patterns": {},
                "cluster_centroids": fit["cluster_centroids"], "cluster_peak_widths": fit["cluster_peak_widths"],
                "sample_seed": "t", "max_distance": DEFAULT_REFILL_MAX_DISTANCE}
        totals = {}
        for mf, gap in ((0, 500), (20, 500), (0, 100)):
            res = client.post(f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints={mf}&max_terminal_gap={gap}",
                              json=body).json()["results"]["demo"]
            shown = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=1&min_footprints={mf}"
                               f"&terminal_gap_threshold={gap}&max_terminal_gap={gap}").json()
            # Every read the read track keeps (after its filters) is labelled, Unassigned included.
            assert res["working_count"] == len(res["assignments"]) == shown["total_in_scope"], (mf, gap)
            totals[(mf, gap)] = res["working_count"]
        assert totals[(0, 500)] > len(fitted)
        assert totals[(20, 500)] < totals[(0, 500)]      # Min footprints applied before assignment
        assert totals[(0, 100)] < totals[(0, 500)]       # Max gap applied before assignment

        before = dict(state.datasets["demo"].cluster_assignments)
        from models.requests import AssignToClustersRequest
        from services import clustering_endpoint
        quiet = clustering_endpoint.run_assign_to_clusters_endpoint(
            state=state, req=AssignToClustersRequest(**body), chrom="chr19", start=47514500, end=47518500,
            spanning=False, publish=False)
        assert quiet["results"]["demo"]["assignments"]
        assert state.datasets["demo"].cluster_assignments == before

        # Published passes: the stored labels are the fit's plus the latest pass's (another cutoff or read filter
        # moves the reads an earlier pass added; a cutoff of 1 is a refill too).
        fit_labels = dict(fitted)
        state.datasets["demo"].cluster_assignments = dict(fit_labels)
        state.datasets["demo"].cluster_refill_added = None
        for cutoff, mf in ((1, 0), (0.05, 0), (0.5, 20)):
            res = client.post(f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints={mf}",
                              json={**body, "max_distance": cutoff}).json()["results"]["demo"]["assignments"]
            stored = state.datasets["demo"].cluster_assignments
            assert {r: c for r, c in stored.items() if r in fit_labels} == fit_labels, cutoff
            assert stored == {**res, **fit_labels}, cutoff
            # Final audit #6: a saved session keeps the fit's labels only (the pass's are live state: a reopened
            # session runs it again; Python's expand_cluster then follows the cutoff the browser shows).
            from models.requests import SessionExportRequest
            from services.sessions_endpoint import build_session_export_for_request
            exported = build_session_export_for_request(state, SessionExportRequest(
                chrom="chr19", start=47514500, end=47518500))["session"]["clustering"]["demo"]["assignments"]
            assert exported == fit_labels, cutoff
        # A new fit's map: nothing of the earlier passes is taken for theirs.
        state.datasets["demo"].cluster_assignments = {r: 0 for r in res}
        client.post(f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints=0", json={**body, "max_distance": 0.5})
        assert all(state.datasets["demo"].cluster_assignments[r] == 0 for r in res)


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_python_client_refill_matches_the_endpoint_and_keeps_fit_labels(standalone_app):
    from browser_client import BrowserClient
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, _state):
        bc = BrowserClient.__new__(BrowserClient)
        bc._post = lambda path, body: client.post(path, json=body).json()
        bc._cluster_feature_rules_for_regions = lambda regions, rules: list(rules or [])
        bc._spanning_param = lambda spanning: "false"
        notebook_filter = {"read_ids": []}
        bc._get = lambda path, params=None: notebook_filter
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        fit = client.post(f"/api/cluster_all?{Q}&min_footprints=0", json={
            "dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "kmeans", "max_reads": 150,
            "sample_seed": "t"}).json()
        fitted = fit["results"]["demo"]["assignments"]
        stored_before = dict(_state.datasets["demo"].cluster_assignments)
        out = bc.refill_cluster_assignments(fit, "demo", chrom="chr19", start=47514500, end=47518500,
                                            min_footprints=0, sample_seed="t")
        # Final audit #7: a notebook refill is a result, never published into the workspace's stored fit (which may
        # be another fit by now).
        assert _state.datasets["demo"].cluster_assignments == stored_before
        assert out["working_count"] == len(out["assignments"]) > len(fitted)
        assert all(out["assignments"][r] == c for r, c in fitted.items() if r in out["assignments"])
        assert set(out["added"]).isdisjoint(fitted)
        assert sum(out["counts"].values()) == out["working_count"]
        # The notebook's read filter (and hidden reads) are the pass's scope, as the panel's are in the browser.
        some = sorted(out["assignments"])[:25]
        notebook_filter["read_ids"] = some
        scoped = bc.refill_cluster_assignments(fit, "demo", chrom="chr19", start=47514500, end=47518500,
                                               min_footprints=0, sample_seed="t")
        assert set(scoped["assignments"]) == set(some)
        hidden = bc.refill_cluster_assignments(fit, "demo", chrom="chr19", start=47514500, end=47518500,
                                               min_footprints=0, sample_seed="t", exclude_read_ids=some[:5])
        assert set(hidden["assignments"]) == set(some[5:])
        with pytest.raises(ValueError):
            bc.refill_cluster_assignments(fit, "demo", chrom="chr19", start=1, end=2, max_distance=2)
        # Final audit #10: the fit's feature thresholds come back with its model and the refill reuses them (it used
        # 0.5 / 90 for a fit at 0.8 / 120).
        combo = client.post(f"/api/cluster_all?{Q}&min_footprints=0", json={
            "dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "combinatorial", "max_reads": 150,
            "sample_seed": "t", "accessibility_threshold": 0.8, "subnucleosomal_threshold": 120}).json()
        assert combo.get("cluster_patterns")
        assert combo["accessibility_threshold"] == 0.8 and combo["subnucleosomal_threshold"] == 120
        sent = []
        post = bc._post
        bc._post = lambda path, body: sent.append(body) or post(path, body)
        bc.refill_cluster_assignments(combo, "demo", chrom="chr19", start=47514500, end=47518500, min_footprints=0,
                                      sample_seed="t")
        assert sent[-1]["accessibility_threshold"] == 0.8 and sent[-1]["subnucleosomal_threshold"] == 120


def test_headless_figure_sends_a_large_refill_cohort_as_a_read_set():
    from services.figure.tracks.reads import large_request_filter_ids, request_filter_param
    members = {f"r{i}" for i in range(6000)}
    clustered = members | {f"x{i}" for i in range(100)}
    assert request_filter_param(None, members, clustered) == ''      # too many for filter_ids
    ids = large_request_filter_ids(None, members, clustered)
    assert isinstance(ids, tuple) and set(ids) == members
    assert large_request_filter_ids(None, {"a"}, {"a", "b"}) == ()   # fits filter_ids: no read set


class _Cache:
    def __init__(self):
        self.store, self.keys = {}, []

    def get(self, key, load):
        self.keys.append(key)
        if key not in self.store:
            self.store[key] = load()
        return self.store[key]


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
@pytest.mark.parametrize("cohort_as_set", [False, True])
def test_headless_figure_refills_a_view_saved_with_only_the_fit_labels(standalone_app, monkeypatch, cohort_as_set):
    """A view saved before its refill pass ran (a 3.1.3 session, or a save while the pass was out): the figure runs
    the pass itself, so it draws the visible cluster's members from the whole working set as the browser does; with
    the refill off it draws the fitted members only. A cohort too large for filter_ids goes as exact ids (a list)."""
    from services.figure.compose import view_filters
    from services.figure.spec import FigureSpec, PanelSpec, TrackSpec, _merge_defaults
    from services.figure.tracks import TrackContext
    from services.figure.tracks import reads as rt
    if cohort_as_set:
        monkeypatch.setattr(rt, "MAX_QUERY_FILTER_IDS", 10)
    chrom, start, end = "chr19", 47514500, 47518500
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        fit = client.post(f"/api/cluster_all?{Q}&min_footprints=0&spanning=false", json={
            "dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "kmeans", "max_reads": 150,
            "sample_seed": "t"}).json()
        fitted = fit["results"]["demo"]["assignments"]
        truth = client.post(f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints=0", json={
            "dataset_ids": ["demo"], "peak_regions": fit["peak_regions"], "cluster_patterns": {},
            "cluster_centroids": fit["cluster_centroids"], "cluster_peak_widths": fit["cluster_peak_widths"],
            "sample_seed": "t", "max_distance": 0.5}).json()["results"]["demo"]["assignments"]
        final = {r: fitted.get(r, c) for r, c in truth.items()}
        sizes = {c: sum(1 for v in final.values() if v == c) for c in set(final.values()) if c >= 0}
        visible = min(sizes, key=sizes.get)
        members = {r for r, c in final.items() if c == visible}
        assert len(members) > sum(1 for c in fitted.values() if c == visible)

        def shown(refill, **extra):
            fe = _merge_defaults({**extra, 
                "readDisplayMode": "all", "allReadsDisplayCap": 5000, "minFootprints": 0, "spanningOnly": False,
                "analysisSampleSeed": "t", "clusterAssignments": {"demo": fitted}, "clusterFocus": {"demo": [visible]},
                "clusterCentroids": fit["cluster_centroids"], "clusterPeakWidths": fit["cluster_peak_widths"],
                "clusterPeakRegions": fit["peak_regions"], "clusterPatterns": {}, "clusterRefill": refill,
                "clusterModelSignature": "sig", **extra})
            ds = {"id": "demo", "data_type": "bam", "layer_type": "bam",
                  "available_layers": {"footprint": True, "nuc": True, "tf": True}}
            panel = PanelSpec("demo", "demo", "demo", "demo", "#3b82f6", ds, [TrackSpec("reads", None)])
            spec = FigureSpec(chrom, start, end, 1000, [panel], fe, "defaults", read_row_height=2)
            cache = _Cache()
            with view_filters(spec, state):
                ctx = TrackContext(state, spec, panel, cache, 1000)
                view = rt._display(ctx)
                cohort = rt.panel_cohort_ids(ctx)
            requests = [dict(k[1:]) for k in cache.keys if k[0] == "reads-compact"]
            shown.cohort = set(cohort or ())
            return {r["id"] for r in view["reads"]}, requests

        ids, requests = shown(True)
        assert ids == members
        # The panel's analyses (composite tracks, annotations, the manifest) use the drawn labels.
        assert shown.cohort == members
        if cohort_as_set:
            assert isinstance(requests[0]["filter_ids"], tuple) and set(requests[0]["filter_ids"]) == members
        off, _ = shown(False)
        assert off == {r for r, c in fitted.items() if c == visible}
        # A fit a merge or split cleared (no model signature): the labels as they are, as in the browser.
        merged, _ = shown(True, clusterModelSignature=None)
        assert merged == off
        # A panel another fit numbered keeps its labels (they name that fit's clusters).
        other, _ = shown(True, clusterModelLabelSpace="f1", clusterLabelSpace={"demo": "f2"})
        assert other == off
        same, _ = shown(True, clusterModelLabelSpace="f1", clusterLabelSpace={"demo": "f1"})
        assert same == members
        # Final audit #1: a fit matched to an earlier fit's numbers refills only the panels it labelled.
        matched, _ = shown(True, clusterModelFitKeys=["other"])
        assert matched == off
        own, _ = shown(True, clusterModelFitKeys=["demo"])
        assert own == members


def test_notebook_settings_round_trip_the_refill_controls():
    from types import SimpleNamespace
    from browser_client import BrowserClient
    from models.requests import JupyterBrowserSettingsRequest
    from services.jupyter_endpoint import queue_browser_settings_update
    from services.jupyter_payloads import build_analysis_state
    from pydantic import ValidationError

    bc = BrowserClient.__new__(BrowserClient)
    sent = []
    bc._post = lambda path, body: sent.append((path, body)) or {"success": True}
    bc.set_cluster_settings(cluster_refill=False, cluster_refill_max_distance=0.3)
    assert sent[-1] == ("/api/jupyter/settings", {"cluster_refill": False, "cluster_refill_max_distance": 0.3})
    with pytest.raises(ValueError):
        bc.set_cluster_settings(cluster_refill_max_distance=1.5)

    jstate = SimpleNamespace(pending_settings_update=None, pending_settings_updates=None, version=0)
    out = queue_browser_settings_update(jstate, JupyterBrowserSettingsRequest(**sent[-1][1]))
    assert out["updated"] == ["cluster_refill", "cluster_refill_max_distance"]
    assert jstate.pending_settings_update["cluster_refill"] is False
    # A figure drawn with no browser tab follows them too.
    from services.figure.notebook_settings import apply
    fe = apply({}, None, jstate)
    assert fe["clusterRefill"] is False and fe["clusterRefillMaxDistance"] == 0.3
    with pytest.raises(ValidationError):
        JupyterBrowserSettingsRequest(cluster_refill_max_distance=2)
    repro = build_analysis_state({"cluster_refill": True, "cluster_refill_max_distance": 0.5})["reproducibility"]
    assert repro["cluster_refill"] is True and repro["cluster_refill_max_distance"] == 0.5


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_named_read_decode_returns_exactly_the_full_loads_reads(standalone_app, monkeypatch):
    """A request naming its reads (filter_ids, or a read set) decodes only those records; its rows are the full
    decode's, record for record, under every read filter (Min footprints, Max gap / Hide terminal gaps, Min footprint
    quality, spanning, duplicates), and the view's full decode, once cached, is used as is."""
    import random
    from services import read_endpoint
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        every = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&min_footprints=0&hide_terminal_gaps=false"
                           f"&spanning=false").json()["reads"]
        names = sorted({r["id"] for r in every})
        rng = random.Random(7)
        picked = rng.sample(names, 300) + ["not-a-read"]

        def clear():
            state._methylation_cache = {}
            state.__dict__.pop("_named_rows_cache", None)
            for name in ("_broad_cache", "_working_set_cache"):
                getattr(state, name).clear()

        def fetch(params, ids, *, full):
            clear()
            monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 10**9 if full else 1)
            if isinstance(ids, list) and len(ids) > 200:
                sid = client.post("/api/read_sets", json={"ids": ids}).json()["set_id"]
                q = f"filter_set={sid}"
            else:
                q = "filter_ids=" + ",".join(ids)
            body = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&include_layers=true&{params}&{q}").json()
            return body

        for params in ("min_footprints=0&hide_terminal_gaps=false&spanning=false",
                       "min_footprints=5&hide_terminal_gaps=true&terminal_gap_threshold=500&spanning=true",
                       "min_footprints=20&hide_terminal_gaps=true&terminal_gap_threshold=500&max_terminal_gap=500&spanning=false",
                       "min_footprints=5&hide_terminal_gaps=true&terminal_gap_threshold=100&max_terminal_gap=100&spanning=true",
                       "min_footprints=0&min_fp_quality=100&include_duplicates=true&hide_terminal_gaps=false&spanning=false"):
            for ids in (picked, picked[:40]):
                scoped = fetch(params, ids, full=False)
                full = fetch(params, ids, full=True)
                key = lambda b: sorted(b["reads"], key=lambda r: r["id"])
                assert key(scoped) == key(full), params
                assert scoped["working_count"] == full["working_count"], params
                assert scoped["server_timings"].get("direct_named_full_hit") is None
                # The scoped decode ran (the direct path or the working-set path, whichever the options take).
                t = scoped["server_timings"]
                assert max(t.get("direct_named_ids", 0), t.get("named_ids", 0)) >= len(ids) - 1, (params, t)
                assert "direct_named_ids" not in full["server_timings"] and "named_ids" not in full["server_timings"]
                # A named load counts the named reads (every one is shown at max_reads=0).
                shown = {r["id"] for r in scoped["reads"]}
                assert scoped["total_in_scope"] == scoped["working_count"] == len(scoped["reads"]), params
                if "spanning=false" in params:
                    assert scoped["total_overlapping"] == len(scoped["reads"]), params
                else:
                    assert scoped["total_spanning"] == len(scoped["reads"]), params
                assert shown <= set(ids)
        # A display cap below the named reads: the same reads drawn, in the same order, cold, warm and full.
        p = "min_footprints=0&hide_terminal_gaps=true&terminal_gap_threshold=500&spanning=false&include_layers=true"
        url = f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=60&{p}&filter_ids={','.join(picked[:200])}"
        monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 10**9)
        clear()
        full_capped = client.get(url).json()
        monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 1)
        clear()
        client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=60&{p}&filter_ids={','.join(picked[100:200])}")
        part_warm = client.get(url).json()
        assert part_warm["server_timings"]["named_decoded_ids"] == 100
        warm_capped = client.get(url).json()
        assert warm_capped["server_timings"]["named_decoded_ids"] == 0
        clear()
        cold_capped = client.get(url).json()
        order = lambda b: [r["id"] for r in b["reads"]]
        assert len(order(full_capped)) == 60
        assert order(cold_capped) == order(full_capped) == order(warm_capped) == order(part_warm)
        assert cold_capped["reads"] == warm_capped["reads"]
        # Warm: reads decoded for this view and options before are reused (a hide/show decodes nothing), with the
        # same rows and totals as a cold decode; another read filter (Max gap) is another cache entry.
        p = "min_footprints=5&hide_terminal_gaps=true&terminal_gap_threshold=500&spanning=false"
        monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 1)
        clear()
        first = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&include_layers=true&{p}"
                           f"&filter_ids={','.join(picked[:120])}").json()
        assert first["server_timings"]["named_decoded_ids"] == 120
        warm = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&include_layers=true&{p}"
                          f"&filter_ids={','.join(picked[:40])}").json()
        assert warm["server_timings"]["named_decoded_ids"] == 0
        clear()
        cold = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&include_layers=true&{p}"
                          f"&filter_ids={','.join(picked[:40])}").json()
        assert cold["server_timings"]["named_decoded_ids"] == 40
        for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning"):
            assert warm[field] == cold[field], field
        assert sorted(warm["reads"], key=lambda r: r["id"]) == sorted(cold["reads"], key=lambda r: r["id"])
        assert "working_sampling" not in warm
        gap = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&include_layers=true"
                         f"&min_footprints=5&spanning=false&max_terminal_gap=499&hide_terminal_gaps=true"
                         f"&filter_ids={','.join(picked[:40])}").json()
        assert gap["server_timings"].get("named_decoded_ids", 40) == 40 or "direct_named_ids" in gap["server_timings"]
        # The view decoded whole already: the named request uses it, with the same rows and totals as a named decode.
        clear()
        monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 10**9)
        p = "min_footprints=0&hide_terminal_gaps=true&terminal_gap_threshold=100&max_terminal_gap=100&spanning=false&include_layers=true"
        client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&{p}&filter_ids={picked[0]}")
        monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 1)
        hit = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&{p}&filter_ids={','.join(picked[:40])}").json()
        assert hit["server_timings"].get("direct_named_full_hit") == 1.0
        monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 1)
        clear()
        named_only = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&{p}&filter_ids={','.join(picked[:40])}").json()
        assert "direct_named_full_hit" not in named_only["server_timings"]
        for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning"):
            assert hit[field] == named_only[field], field
        assert hit["reads"] == named_only["reads"]
        # The view in the broad cache already (the display's load): its rows, the named reads' totals and order.
        p = "min_footprints=5&hide_terminal_gaps=true&terminal_gap_threshold=500&spanning=false&include_layers=true"
        url = f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=60&{p}&filter_ids={','.join(picked[:200])}"
        clear()
        named_cold = client.get(url).json()
        clear()
        client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&{p}")
        broad = client.get(url).json()
        assert broad["server_timings"].get("broad_cache_hit") == 1.0, broad["server_timings"]
        for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning"):
            assert broad[field] == named_cold[field], field
        assert [r["id"] for r in broad["reads"]] == [r["id"] for r in named_cold["reads"]]


def test_a_min_footprints_in_the_url_decides_the_uncalled_rule():
    """Final 3.1.4 audit #9: with the client's policy at All reads (min_footprints=-1), a refill at Min footprints 0
    (written into its URL) also sent hide_uncalled=false and admitted uncalled reads."""
    from browser_client import BrowserClient
    bc = BrowserClient.__new__(BrowserClient)
    bc._read_policy = {"min_footprints": -1, "hide_uncalled": False}   # set_read_policy(min_footprints=-1)
    url = "/api/assign_to_clusters?chrom=chr1&start=1&end=9&spanning=false&min_footprints=0&max_terminal_gap=0"
    _url, params, _body = bc._with_read_policy(url, None, {})
    assert "hide_uncalled" not in params and "min_footprints" not in params
    # A URL at All reads keeps the uncalled reads; no threshold anywhere takes the policy's rule.
    _url, params, _body = bc._with_read_policy("/api/assign_to_clusters?min_footprints=-1", None, {})
    assert "hide_uncalled" not in params
    _url, params, _body = bc._with_read_policy("/api/assign_to_clusters?chrom=chr1", None, {})
    assert params.get("hide_uncalled") == "false" and params.get("min_footprints") == "-1"


def test_python_cluster_tsv_keeps_the_fit_not_a_refill_pass():
    """3.1.4 merge Codex #10: /api/jupyter/clusters?fit_only=true (the client's cluster TSV) leaves out the labels a
    live refill pass added; without it the live labels, as before."""
    from types import SimpleNamespace
    from services.jupyter_endpoint import get_clusters_payload
    stored = {"a": 0, "b": 1, "n": 0}
    ds = SimpleNamespace(cluster_assignments=stored, cluster_refill_added=None)
    ds.cluster_refill_added = (stored, {"n": 0})
    state = SimpleNamespace(get_dataset=lambda i: ds if i == "d" else None, datasets={"d": ds})
    import services.jupyter_endpoint as je
    orig = je.resolve_dataset_id
    je.resolve_dataset_id = lambda st, i: i
    try:
        assert set(get_clusters_payload(state, "d", fit_only=True)["assignments"]) == {"a", "b"}
        assert set(get_clusters_payload(state, "d")["assignments"]) == {"a", "b", "n"}
    finally:
        je.resolve_dataset_id = orig


def test_a_navigation_projection_never_makes_refill_labels_the_fit(standalone_app):
    """3.1.4 merge Codex #3: after a refill with a tight cutoff (reads it leaves Unassigned), a dynamic reassignment
    publish (no cutoff) does not relabel the refill's reads and does not make them the fit's; the next refill pass
    still replaces them."""
    from services.clustering_endpoint import fit_assignments
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        fit = client.post(f"/api/cluster_all?{Q}&min_footprints=0", json={
            "dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "kmeans", "max_reads": 150, "sample_seed": "t"}).json()
        fit_labels = dict(fit["results"]["demo"]["assignments"])
        body = {"dataset_ids": ["demo"], "peak_regions": fit["peak_regions"], "cluster_patterns": {},
                "cluster_centroids": fit["cluster_centroids"], "cluster_peak_widths": fit["cluster_peak_widths"],
                "sample_seed": "t"}
        ds = state.datasets["demo"]
        ds.cluster_assignments, ds.cluster_refill_added = dict(fit_labels), None
        client.post(f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints=0", json={**body, "max_distance": 0.05})
        refilled = dict(ds.cluster_assignments)
        added = {r: c for r, c in refilled.items() if r not in fit_labels}
        assert any(c == UNASSIGNED_CLUSTER_ID for c in added.values())
        # A pan's dynamic reassignment over the same reads, no cutoff.
        client.post(f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints=0", json=body)
        assert {r: ds.cluster_assignments[r] for r in added} == added
        assert fit_assignments(ds) == fit_labels
        # The refill's next pass (another cutoff) still moves its own reads.
        client.post(f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints=0", json={**body, "max_distance": 1})
        assert fit_assignments(ds) == fit_labels


def test_python_dissolve_and_auto_cull_never_make_refill_labels_the_fit(monkeypatch):
    """3.1.5 integration audit #2: a client sending the live labels (Python get_clusters() while a refill pass's
    labels are stored) to dissolve_cluster or auto_cull_clusters acts on the fit; the refill-only read never becomes
    part of the stored fit, also when the feature rows match it by another name (Codex r2 #2). Labels that are not
    the live map (a fit the browser restored locally) are used as sent (Codex r2 #1)."""
    from types import SimpleNamespace
    import services.clustering_endpoint as ce

    feats = {"a": [1.0, 0.0], "b": [0.0, 1.0], "c": [0.0, 0.9], "n": [1.0, 0.1]}

    def rows(*, assignments_by_dataset, **_kw):
        labels = assignments_by_dataset.get("d", {})
        # A row for every read in the window, as the collector does when it matches a read by another name: a read
        # it has no label for comes back as -1.
        ids = list(feats)
        return ["d"], [], {}, ([feats[r] for r in ids], [("d", r) for r in ids], [labels.get(r, -1) for r in ids]), None

    monkeypatch.setattr(ce, "assigned_cluster_feature_rows", rows)

    def fresh(fit=None):
        fit = fit or {"a": 0, "b": 1, "c": 2}
        stored = {**fit, "n": 0}
        ds = SimpleNamespace(cluster_assignments=stored, cluster_refill_added=(stored, {"n": 0}))
        return ds, SimpleNamespace(get_dataset=lambda i: ds if i == "d" else None, datasets={"d": ds}), stored

    def cull(state, labels):
        req = SimpleNamespace(sample_seed=None, current_assignments={"d": dict(labels)}, min_fraction=0.0,
                              max_cosine_similarity=1.0, merge_strategy=None, merge_threshold=None)
        return ce.run_auto_cull_clusters_endpoint(state=state, req=req, chrom="chr1", start=0, end=100, spanning=False)

    ds, state, live = fresh()
    req = SimpleNamespace(sample_seed=None, cluster_to_dissolve=2, current_assignments={"d": dict(live)})
    out = ce.run_dissolve_cluster_endpoint(state=state, req=req, chrom="chr1", start=0, end=100, spanning=False)
    assert set(ce.fit_assignments(ds)) == {"a", "b", "c"}
    assert "n" not in out["results"]["d"]["assignments"]

    ds, state, live = fresh()
    out = cull(state, live)
    assert set(ce.fit_assignments(ds)) == {"a", "b", "c"}
    assert "n" not in out["results"]["d"]["assignments"]

    # A fit restored in the browser (other labels than the server's live map, n a member of it): used as sent.
    ds, state, _live = fresh({"a": 1, "b": 0, "c": 2})
    cull(state, {"a": 0, "b": 1, "c": 2, "n": 0})
    assert ce.fit_assignments(ds).get("n") == 0

    # Without a live refill the client's labels are used as sent.
    ds, state, live = fresh()
    ds.cluster_refill_added = None
    cull(state, live)
    assert set(ce.fit_assignments(ds)) == {"a", "b", "c", "n"}
