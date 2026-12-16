"""Codex round 4 findings fixed on the server side; each failed on 2ffd7b28e (co/red5)."""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from test_clustering_endpoint import FakeClusterState
from test_headless_figure_options import paths, state  # noqa: F401  (fixtures)


def _assign(state, **fields):
    from models.requests import AssignToClustersRequest, PeakRegion
    from services.clustering_endpoint import run_assign_to_clusters_endpoint
    req = AssignToClustersRequest(dataset_ids=["ds1"], peak_regions=[PeakRegion(start=100, end=120, mode="accessibility")],
                                  cluster_patterns={1: [1], 2: [0]}, sample_seed="s", **fields)
    return run_assign_to_clusters_endpoint(state=state, req=req, chrom="chr1", start=100, end=130, spanning=False)


def test_r4_6_a_model_never_merges_into_assignments_with_no_fit_recorded():
    state = FakeClusterState()
    state.datasets["ds1"] = SimpleNamespace(cluster_assignments={"old": 7}, cluster_fit_id=None)
    _assign(state, label_space="fit:M")
    assert state.datasets["ds1"].cluster_assignments == {"old": 7}
    assert state.datasets["ds1"].cluster_fit_id is None


def _empty_fit(state, **extra):
    from models.requests import ClusterAllRequest
    from services.clustering_endpoint import run_cluster_all_endpoint
    fields = dict(method="kmeans", k=2, dataset_ids=["ds1"], read_ids={"ds1": []}, label_space="fit:new",
                  peak_regions=[{"start": 105, "end": 115}])
    fields.update(extra)
    return run_cluster_all_endpoint(state=state, req=ClusterAllRequest(**fields), chrom="chr1", start=100, end=130,
                                    spanning=False)


def test_r4_15_a_cancelled_empty_fit_leaves_the_stored_clustering():
    from services import background_work as bw
    state = FakeClusterState()
    state.datasets["ds1"] = SimpleNamespace(cluster_assignments={"old": 1}, cluster_fit_id="fit:old")
    token = threading.Event()
    token.set()
    bw._local.cancel = token
    try:
        with pytest.raises(bw.Cancelled):
            _empty_fit(state)
    finally:
        bw._local.cancel = None
    assert state.datasets["ds1"].cluster_assignments == {"old": 1}
    assert state.datasets["ds1"].cluster_fit_id == "fit:old"


def test_r4_15_a_fit_with_no_active_peak_is_published_empty():
    state = FakeClusterState()
    state.peak_regions = []
    state.datasets["ds1"] = SimpleNamespace(cluster_assignments={"old": 1}, cluster_fit_id="fit:old",
                                            cluster_element_info={"n": 1})
    _empty_fit(state, read_ids=None, peak_regions=[])
    assert not state.datasets["ds1"].cluster_assignments
    assert state.datasets["ds1"].cluster_fit_id == "fit:new"
    assert state.datasets["ds1"].cluster_element_info is None


def test_r4_7_annotation_clustering_leaves_out_hidden_reads():
    from models.requests import AnnotationClusterRequest
    from services.annotations_endpoint import _per_dataset_read_names
    req = AnnotationClusterRequest.model_validate({
        "peak_regions": [{"start": 0, "end": 10}], "annotation_types": ["x"], "dataset_ids": ["ds1"], "chrom": "chr1",
        "start": 0, "end": 100, "exclude_read_ids": {"ds1": ["read-b"]}})
    _q, names = _per_dataset_read_names(FakeClusterState(), "chr1", 0, 100, ["ds1"], request=req)
    assert names == {"ds1": {"read-a"}}


def test_r4_20_headless_recluster_records_its_own_features(state, paths):  # noqa: F811
    import copy
    import headless_figure_data as hfd
    from models.requests import RenderClusterRequest
    from services.figure.recluster import recluster_request
    session = hfd.session(paths)
    session["frontend"]["clusterPeakRegions"] = [{"start": 1, "end": 2, "mode": "accessibility"}]
    session["frontend"]["clusterWindowPeaks"] = {"x": [[1, 2]]}
    reply = recluster_request(RenderClusterRequest(session=copy.deepcopy(session), method="kmeans", k=3, seed="s"), state, None)
    fe = reply["session"]["frontend"]
    feats = reply["cluster"]["features"]
    assert fe["clusterPeakRegions"] == [{"start": a, "end": b, "mode": reply["cluster"]["feature_mode"]} for a, b in feats]
    assert fe["clusterWindowPeaks"] == {}


def test_r4_17_headless_recluster_keeps_an_empty_branch_and_ignore_keeps_the_focus(state, paths):  # noqa: F811
    import copy
    import headless_figure_data as hfd
    from test_headless_figure_recluster import recluster
    base = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    key, assignments = base["results"][0]["state_key"], base["results"][0]["assignments"]
    # A child branch computed for this panel with none of its reads: the panel draws none, so nothing is clustered.
    session = copy.deepcopy(base["session"])
    fe = session["frontend"]
    fe.pop("filteredReadIds", None)
    fe["clusterAssignments"][key] = {}
    fe["clusterTreeNodes"] = {"root": {"id": "root", "parentId": None, "assignments": {}},
                              "n1": {"id": "n1", "parentId": "root", "assignments": {key: {}}}}
    fe["activeClusterTreeNodeId"] = "n1"
    got = {r["state_key"]: r for r in recluster(state, session, method="kmeans", k=2, seed="s")["results"]}[key]
    assert got["assignments"] == {}
    # saved_read_filters="ignore" drops only the saved filter: a focus still limits the population.
    session = copy.deepcopy(base["session"])
    fe = session["frontend"]
    fe.pop("filteredReadIds", None)
    fe["clusterAssignments"][key] = {"ghost-read": 0, **{r: 1 for r in assignments}}
    fe.setdefault("clusterFocus", {})[key] = [0]
    got = {r["state_key"]: r for r in recluster(state, session, method="kmeans", k=2, seed="s",
                                                 saved_read_filters="ignore")["results"]}[key]
    assert set(got["assignments"]) <= {"ghost-read"}


def test_r5_a_no_peak_fit_never_clears_a_window_of_an_unrequested_dataset():
    state = FakeClusterState()
    state.peak_regions = []
    state.datasets["ds2"] = SimpleNamespace(cluster_assignments={"x": 1}, cluster_fit_id="fit:ds2")
    _empty_fit(state, read_ids=None, peak_regions=[],
               viewports=[{"dataset_id": "ds2", "result_key": "ds2", "chrom": "chr1", "start": 100, "end": 130}])
    assert state.datasets["ds2"].cluster_assignments == {"x": 1}


def test_r5_headless_focus_on_a_segment_never_widens_to_its_siblings(state, paths, monkeypatch):  # noqa: F811
    import copy
    import headless_figure_data as hfd
    import services.correspondence_clustering as cc
    import services.figure.recluster as rc
    from test_headless_figure_recluster import recluster
    base = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    key, assignments = base["results"][0]["state_key"], base["results"][0]["assignments"]
    r0 = sorted(assignments)[0]
    session = copy.deepcopy(base["session"])
    fe = session["frontend"]
    fe["filteredReadIds"] = {key: [r0]}
    fe["clusterAssignments"][key] = {f"{r0}_1": 0, f"{r0}_2": 1}
    fe.setdefault("clusterFocus", {})[key] = [0]
    seen = {}
    orig = cc.run

    def spy(st, req, *a, **k):
        seen.update({v.result_key: v.read_ids for v in req.viewports})
        return orig(st, req, *a, **k)
    monkeypatch.setattr(cc, "run", spy)
    monkeypatch.setattr(rc, "_saved_reads_in_data", lambda *_a: True, raising=False)
    recluster(state, session, method="kmeans", k=2, seed="s")
    assert seen[key] == [f"{r0}_1"]
