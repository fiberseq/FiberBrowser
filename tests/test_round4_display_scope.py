"""Codex round 3 open items on the server and headless side (#5, #12, #14, #15, #16, #17): every analysis uses exactly
the reads each panel displays, and the server's clustering is the browser's. Written before the fixes; each failed on
24b667f21 (the merge of fix/fb-314 96ed227a8)."""
from __future__ import annotations

import copy
from types import SimpleNamespace

import headless_figure_data as hfd
from test_headless_figure_options import paths, state  # noqa: F401  (fixtures)
from test_clustering_endpoint import FakeClusterState


def _assign(state, **fields):
    from models.requests import AssignToClustersRequest, PeakRegion
    from services.clustering_endpoint import run_assign_to_clusters_endpoint
    req = AssignToClustersRequest(dataset_ids=["ds1"], peak_regions=[PeakRegion(start=100, end=120, mode="accessibility")],
                                  cluster_patterns={1: [1], 2: [0]}, sample_seed="s", **fields)
    return run_assign_to_clusters_endpoint(state=state, req=req, chrom="chr1", start=100, end=130, spanning=False)


# ---- #5 dynamic reassignment -------------------------------------------------------------------------------------
def test_dynamic_reassignment_leaves_out_a_window_s_hidden_reads():
    state = FakeClusterState()
    out = _assign(state, viewports=[{"dataset_id": "ds1", "result_key": "ds1", "chrom": "chr1", "start": 100, "end": 130,
                                     "exclude_read_ids": ["read-b"]}])
    assert set(out["results"]["ds1"]["assignments"]) == {"read-a"}


def test_dynamic_reassignment_never_merges_one_fit_into_another_s_stored_clustering():
    state = FakeClusterState()
    state.datasets["ds1"] = SimpleNamespace(cluster_assignments={"read-z": 7}, cluster_fit_id="fit:Z")
    _assign(state, label_space="fit:M")
    assert state.datasets["ds1"].cluster_assignments == {"read-z": 7}
    assert state.datasets["ds1"].cluster_fit_id == "fit:Z"
    state.datasets["ds1"] = SimpleNamespace(cluster_assignments={"read-z": 7}, cluster_fit_id="fit:M")
    _assign(state, label_space="fit:M")
    assert set(state.datasets["ds1"].cluster_assignments) == {"read-z", "read-a", "read-b"}


# ---- #14 an empty fit is published ---------------------------------------------------------------------------------
def test_an_empty_fit_clears_the_dataset_s_stored_clustering():
    from models.requests import ClusterAllRequest
    from services.clustering_endpoint import run_cluster_all_endpoint
    state = FakeClusterState()
    state.datasets["ds1"] = SimpleNamespace(cluster_assignments={"old": 1}, cluster_fit_id="fit:old")
    run_cluster_all_endpoint(state=state, req=ClusterAllRequest(method="kmeans", k=2, dataset_ids=["ds1"],
                                                               read_ids={"ds1": []}, label_space="fit:new",
                                                               peak_regions=[{"start": 105, "end": 115}]),
                             chrom="chr1", start=100, end=130, spanning=False)
    assert not state.datasets["ds1"].cluster_assignments
    assert state.datasets["ds1"].cluster_fit_id == "fit:new"


# ---- #15 the server's notebook read filter ------------------------------------------------------------------------
def test_cluster_all_and_sort_follow_the_notebook_read_filter(monkeypatch):
    from models.requests import ClusterAllRequest
    from services import clustering_endpoint
    import state.runtime_state as rs
    monkeypatch.setattr(rs, "get_jupyter_runtime_state", lambda: SimpleNamespace(read_filter={"ds1": ["read-a"]}))
    from models.domain import WorkingSet

    class Covering(FakeClusterState):
        def build_working_set(self, dataset_id, chrom, start, end, spanning=False, min_footprints=0, **kwargs):
            reads = [{"id": f"read-{c}", "intervals": [[0, 30, 150 if c in "ab" else -30]]} for c in "abcd"]
            return WorkingSet(reads, total_overlapping=4, total_spanning=4, chrom=chrom, start=start, end=end)

    out = clustering_endpoint.run_cluster_all_endpoint(
        state=Covering(), req=ClusterAllRequest(method="kmeans", k=1, dataset_ids=["ds1"], peak_regions=[{"start": 105, "end": 115}]),
        chrom="chr1", start=100, end=130, spanning=False)
    assert set(out["results"]["ds1"]["assignments"]) == {"read-a"}


# ---- #12 hidden lifted rows stay exact -----------------------------------------------------------------------------
def test_a_hidden_linear_placement_does_not_hide_its_sibling_placement():
    from models.requests import SortReadsRequest
    from services.filtering_endpoint import _cluster_assignments_for_sort
    from services.lift.cohort import record_key
    one = 'lift-cohort:v1 ["ds1","m","seq",0,"chain1"]'
    two = 'lift-cohort:v1 ["ds1","m","seq",0,"chain2"]'
    if not record_key(one):
        import pytest
        pytest.skip("cohort identity format")
    req = SortReadsRequest(dataset_ids=["ds1"], cluster_assignments={"ds1": {one: 0, two: 1}}, exclude_read_ids={"ds1": [one]})
    assert _cluster_assignments_for_sort(SimpleNamespace(get_dataset=lambda _d: None), req, "ds1") == {two: 1}


# ---- #16 headless panel membership --------------------------------------------------------------------------------
def test_headless_panels_draw_their_split_reads_notebook_filter_and_only_their_branch():
    from services.figure.tracks.reads import _panel_state
    fe = {"panels": [{"id": "pa", "stateKey": "A", "datasetId": "dA", "contentType": "dataset"},
                     {"id": "pb", "stateKey": "B", "datasetId": "dB", "contentType": "dataset"}],
          "splitPanelReads": {"A": ["a"]}, "jupyterReadFilter": {"dB": ["b1"]},
          "clusterAssignments": {"A": {"a": 0}, "B": {"b1": 0, "b2": 1}},
          "clusterTreeNodes": {"root": {"parentId": None}, "child": {"parentId": "root", "assignments": {"A": {"a": 0}}}},
          "activeClusterTreeNodeId": "child"}
    assert _panel_state(fe, "A")["filter"] == {"a"}
    assert _panel_state(fe, "B")["filter"] == {"b1"}
    assert _panel_state(fe, "B")["branch_active"] is False


def test_headless_recluster_never_widens_a_focused_panel_and_drops_the_old_model(state, paths, monkeypatch):
    from test_headless_figure_recluster import recluster
    import services.figure.recluster as rc
    base = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    first = base["results"][0]
    key, assignments = first["state_key"], first["assignments"]
    session = copy.deepcopy(base["session"])
    fe = session["frontend"]
    # The panel shows one focused cluster whose reads are not at this locus: its population here is empty, never
    # every read (the unmatched-filter fallback is for a saved read filter only).
    fe["clusterAssignments"][key] = {"ghost-read": 0, **{r: 1 for r in assignments}}
    fe.setdefault("clusterFocus", {})[key] = [0]
    fe.pop("filteredReadIds", None)
    focused = {"ghost-read"}
    fe.update(clusterCentroids={"0": [1.0]}, clusterModelLabelSpace="fit:old", clusterModelSignature="sig",
              dynamicClustering=True, clusterPatterns={"0": [1]})
    monkeypatch.setattr(rc, "_saved_reads_in_data", lambda *_a: False)
    reply = recluster(state, session, method="kmeans", k=2, seed="s")
    got = {r["state_key"]: r for r in reply["results"]}[key]
    assert set(got["assignments"]) <= focused
    out = reply["session"]["frontend"]
    assert not out.get("clusterCentroids") and not out.get("clusterPatterns") and not out.get("dynamicClustering")
    assert out.get("clusterModelLabelSpace") is None and out.get("clusterModelSignature") is None


def test_render_similarity_counts_only_the_reads_the_track_draws(monkeypatch):
    """#15: the render's similarity order was computed on the whole working set before its max_reads stride sample."""
    import services.render_endpoint as re_mod
    from models.domain import WorkingSet
    from models.requests import RenderRequest
    seen = {}
    monkeypatch.setattr(re_mod, "shared_similarity_order", lambda *a, drawn=None, **k: seen.update(drawn or {}) or {})
    monkeypatch.setattr(re_mod, "render_composite", lambda *a, **k: b"", raising=False)

    class State:
        datasets = {"A": SimpleNamespace(cluster_assignments={f"r{i}": i % 2 for i in range(10)}), "B": SimpleNamespace(cluster_assignments={})}
        dataset_order = ["A", "B"]
        def translate_chrom(self, c): return c
        def resolve_dataset_id(self, d=None): return d or "A"
        def get_dataset(self, d): return self.datasets.get(d)
        fire_df = None
        gtf_data = None
        def build_working_set(self, dataset_id, chrom, start, end, *a, **kw):
            return WorkingSet([{"id": f"r{i}", "intervals": [[0, 10, 0]]} for i in range(10)], 10, 10, chrom, start, end)
    try:
        re_mod._render_sync(RenderRequest(chrom="chr1", start=0, end=100, dataset_ids=["A", "B"],
                                          tracks=["reads"], use_clusters=True, max_reads=5), State())
    except Exception:
        pass  # (drawing needs a real renderer; the order is decided before)
    assert seen and len(seen["A"]) == 5


def test_a_projection_map_holds_only_the_reads_the_panel_shows(monkeypatch):
    """#12: with the full clustering sent for the map, a hidden read (and one outside the notebook filter) was mapped."""
    import services.clustering_endpoint as ce
    import state.runtime_state as rs
    from models.requests import SortReadsRequest
    from services.filtering_endpoint import _sort_projection_for_request
    from services.analysis_query import AnalysisReadQuery
    seen = {}
    monkeypatch.setattr(ce, "run_cluster_projection_endpoint", lambda *, state, req, **k: seen.update(req.cluster_assignments) or {"n_reads": 0})
    monkeypatch.setattr(rs, "get_jupyter_runtime_state", lambda: SimpleNamespace(read_filter={"ds1": ["a", "hidden"]}))
    state = FakeClusterState()
    req = SortReadsRequest(dataset_ids=["ds1"], sort_by="projection", read_ids={"ds1": ["a"]}, exclude_read_ids={"ds1": ["hidden"]},
                           projection={"peak_regions": [], "cluster_assignments": {"ds1": {"a": 0, "b": 1, "hidden": 0}}})
    query = AnalysisReadQuery.from_request(state, chrom="chr1", start=0, end=100, dataset_ids=["ds1"], read_ids_by_dataset=req.read_ids)
    _sort_projection_for_request(state, req, query, chrom="chr1", start=0, end=100, spanning=False)
    assert seen == {"ds1": {"a": 0}}


def test_annotation_clustering_fits_only_the_displayed_reads(monkeypatch):
    """#9: Cluster by annotations fitted every read in the region, hidden and filtered-out ones too."""
    import services.annotations_endpoint as ae
    from models.requests import AnnotationClusterRequest
    seen = {}

    def fake_query(state, **kw):
        seen["kw"] = kw
        return SimpleNamespace(dataset_ids=kw["dataset_ids"], build_working_set=lambda s, d: None)
    monkeypatch.setattr(ae.AnalysisReadQuery, "from_request", staticmethod(fake_query))
    req = AnnotationClusterRequest.model_validate({
        "peak_regions": [{"start": 0, "end": 10}], "annotation_types": ["x"], "dataset_ids": ["A"], "chrom": "chr1",
        "start": 0, "end": 100, "read_ids": {"A": ["a1", "a2"]}, "exclude_read_ids": {"A": ["a2"]}})
    ae._per_dataset_read_names(SimpleNamespace(), "chr1", 0, 100, ["A"], request=req)
    assert seen["kw"].get("read_ids_by_dataset") == {"A": ["a1", "a2"]}
    assert seen["kw"].get("exclude_read_ids_by_dataset") == {"A": ["a2"]}
    assert seen["kw"].get("notebook_scope") is True


def test_a_graph_run_never_fits_a_read_hidden_in_every_panel_of_its_observation():
    """#9: graph observations carried no hidden reads; the region fit took every read of the path."""
    from models.requests import RegionViewport
    from services.graph_panel import analysis as ga
    spec = {"observations": [{"id": "o1", "dataset_id": "A", "kind": "linear", "chrom": "chr1", "read_ids": None,
                              "exclude_read_ids": ["h1"]},
                             {"id": "o2", "dataset_id": "A", "kind": "linear", "chrom": "chr1", "read_ids": None}],
            "regions": [], "target": "t"}
    from models.requests import FrameBlock
    blk = [FrameBlock(feature=0, frame=(0, 10), genomic=(0, 10), reverse=False)]
    views = [RegionViewport(chrom="chr1", start=0, end=10, dataset_id="A", result_key="o1", blocks=blk),
             RegionViewport(chrom="chr1", start=0, end=10, dataset_id="A", result_key="o2", blocks=blk)]
    settings = dict(method="kmeans", k=2, max_reads=None, sample_seed=None, subnucleosomal_threshold=90,
                    accessibility_threshold=0.5, cluster_feature_rules=[], resolution=1.0, balance_windows=True)
    req = ga._request(spec, [], views, settings)
    assert req.exclude_read_ids_by_view == {"o1": ["h1"]}
