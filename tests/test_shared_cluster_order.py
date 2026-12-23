"""One cluster order for every open sample (user report against 3.1.3: clusters not in a consistent sort order between
open samples). The server side: sorts report per-cluster sums so requests pool into one order; a linked similarity
order places every dataset's clusters; the headless render draws datasets in one shared order; separately clustered
comparison views are numbered after the first view's nearest state."""
from types import SimpleNamespace

import numpy as np

import services.filtering_endpoint as fe
from models.requests import RenderRequest, SortReadsRequest

KW = dict(start=0, end=100, gene_regions=[], peak_regions=[], scope_windows=None,
          gene_regions_by_key={}, transcription_genes=[])


def _reads(assignments):
    return [{"id": r} for r in assignments]


def test_metric_sort_reports_cluster_sums_so_split_requests_pool(monkeypatch):
    # Two requests (a split panel sorts in a request of its own). Alone, B puts cluster 1 first; pooled, 0 leads.
    metric = {"a1": 9, "a2": 9, "a3": 1, "b1": 2, "b2": 3}
    monkeypatch.setattr(fe, "_compute_sort_metric", lambda read, **k: metric[read["id"]])
    req = SimpleNamespace(sort_by="x", rule=None, layer=None, transcription_state=None, descending=True)
    a = {"a1": 0, "a2": 0, "a3": 1}
    b = {"b1": 0, "b2": 1}
    ra = fe._sort_dataset_reads(_reads(a), a, req=req, **KW)
    rb = fe._sort_dataset_reads(_reads(b), b, req=req, **KW)
    assert rb["cluster_order"] == [1, 0]
    assert ra["cluster_stats"] == {"0": {"sum": 18.0, "n": 2}, "1": {"sum": 1.0, "n": 1}}
    assert rb["cluster_stats"] == {"0": {"sum": 2.0, "n": 1}, "1": {"sum": 3.0, "n": 1}}
    # Pooled means: 0 -> 20/3, 1 -> 4/2: one order, 0 first, for both panels (the browser's pooledClusterOrder).
    pooled = {c: (ra["cluster_stats"][c]["sum"] + rb["cluster_stats"][c]["sum"])
              / (ra["cluster_stats"][c]["n"] + rb["cluster_stats"][c]["n"]) for c in ("0", "1")}
    assert pooled["0"] > pooled["1"]


def test_value_sort_reports_cluster_sums_without_missing_values():
    req = SimpleNamespace(descending=True, molecule_metric="nuc.nrl")
    values = {"r1": 5.0, "r2": None, "r3": 2.0}
    assignments = {"r1": 0, "r2": 0, "r3": 1}
    hub = lambda read, ds: values[read["id"]]  # noqa: E731 (a value evaluator, as the hub sort passes)
    out = fe._sort_by_values(_reads(assignments), assignments, req, "ds", hub_count=hub)
    assert out["cluster_stats"] == {"0": {"sum": 5.0, "n": 1}, "1": {"sum": 2.0, "n": 1}}


def test_linked_similarity_places_clusters_the_first_dataset_lacks(monkeypatch):
    orders = {"ds1": [2, 0], "ds2": [1, 0, 2]}
    monkeypatch.setattr(fe, "sort_similarity_for_dataset",
                        lambda state, ds, *a, **k: {"cluster_order": list(orders[ds]), "read_sort_order": []})
    monkeypatch.setattr(fe, "_cluster_assignments_for_sort", lambda state, req, ds: {})
    query = SimpleNamespace(
        dataset_ids=["ds1", "ds2"], sample_seed="s", chrom="chr1",
        read_ids_for_dataset=lambda ds: None,
        _explicit_read_ids_for_dataset=lambda ds: None,
        notebook_read_ids_for_dataset=lambda ds: None,
    )
    req = SortReadsRequest(dataset_ids=["ds1", "ds2"], sort_by="similarity", linked=True)
    out = fe._sort_similarity_for_request(None, req, query, start=0, end=100, spanning=False)["results"]
    assert out["ds1"]["cluster_order"] == out["ds2"]["cluster_order"] == [2, 0, 1]


def test_render_request_defaults_to_a_shared_cluster_order():
    assert RenderRequest().cluster_order_scope == "shared"
    assert RenderRequest(cluster_order_scope="per_panel").cluster_order_scope == "per_panel"


def test_render_draws_every_dataset_of_a_fit_in_one_similarity_order(monkeypatch):
    import services.render_endpoint as re_mod

    orders = {"ds1": [2, 0], "ds2": [0, 1, 2], "ds3": [1]}
    seen_read_ids = []

    def fake(state, ds, *a, **k):
        seen_read_ids.append(k.get("read_ids"))
        return {"cluster_order": list(orders[ds]), "read_sort_order": []}
    monkeypatch.setattr(re_mod, "sort_similarity_for_dataset", fake)
    datasets = {ds: SimpleNamespace(cluster_assignments={"r": 0}, cluster_fit_id="fit1") for ds in orders}
    state = SimpleNamespace(get_dataset=datasets.get)
    shared = re_mod.shared_similarity_order(state, RenderRequest(use_clusters=True, read_ids=["r"]), list(orders), "chr1", 0, 100, "s")
    assert shared == {"ds1": [2, 0, 1], "ds2": [2, 0, 1], "ds3": [2, 0, 1]}
    # Similarity on the reads the render draws.
    assert seen_read_ids and all(r == ["r"] for r in seen_read_ids)
    # An explicit order for a dataset keeps it out of the pre-pass; per_panel keeps per-dataset orders.
    explicit = RenderRequest(use_clusters=True, cluster_order={"ds1": [0, 2]})
    assert re_mod.shared_similarity_order(state, explicit, list(orders), "chr1", 0, 100, "s")["ds2"] == [0, 1, 2]
    per_panel = RenderRequest(use_clusters=True, cluster_order_scope="per_panel")
    assert re_mod.shared_similarity_order(state, per_panel, list(orders), "chr1", 0, 100, "s") is None


def test_render_does_not_force_separately_fitted_datasets_into_one_order(monkeypatch):
    import services.render_endpoint as re_mod

    orders = {"ds1": [2, 0], "ds2": [0, 1, 2], "ds3": [1, 0]}
    monkeypatch.setattr(re_mod, "sort_similarity_for_dataset",
                        lambda state, ds, *a, **k: {"cluster_order": list(orders[ds]), "read_sort_order": []})
    fits = {"ds1": "fitA", "ds2": "fitB", "ds3": "fitA"}
    datasets = {ds: SimpleNamespace(cluster_assignments={"r": 0}, cluster_fit_id=fits[ds]) for ds in orders}
    shared = re_mod.shared_similarity_order(SimpleNamespace(get_dataset=datasets.get), RenderRequest(use_clusters=True),
                                            list(orders), "chr1", 0, 100, "s")
    assert shared == {"ds1": [2, 0, 1], "ds3": [2, 0, 1]}


def test_cluster_all_records_one_fit_id_for_its_datasets():
    from services.clustering_results import assemble_cluster_all_results

    datasets = {ds: SimpleNamespace(cluster_assignments={}, cluster_fit_id=None) for ds in ("a", "b")}
    state = SimpleNamespace(get_dataset=datasets.get)
    common = dict(dataset_read_stats={}, state=state)
    assemble_cluster_all_results(assignments={"a::r1": 0, "b::r2": 1}, dataset_read_ids={"a": ["r1"], "b": ["r2"]},
                                 dataset_ids=["a", "b"], **common)
    assert datasets["a"].cluster_fit_id and datasets["a"].cluster_fit_id == datasets["b"].cluster_fit_id
    first = datasets["a"].cluster_fit_id
    assemble_cluster_all_results(assignments={"b::r2": 0}, dataset_read_ids={"b": ["r2"]}, dataset_ids=["b"], **common)
    assert datasets["b"].cluster_fit_id != first and datasets["a"].cluster_fit_id == first


def test_separately_clustered_views_take_the_first_views_numbers():
    from services.matched_view_clustering import _match_view_labels

    rng = np.random.default_rng(0)
    # Two states per view at feature rows near (0, 0) and (1, 1); view R fitted on its own numbered them 3 (near 1,1)
    # and 2 (near 0,0) after L's 0 (near 0,0) and 1 (near 1,1).
    X = np.vstack([rng.normal(0, 0.05, (5, 2)), rng.normal(1, 0.05, (5, 2)),
                   rng.normal(1, 0.05, (5, 2)), rng.normal(0, 0.05, (5, 2))]).astype(np.float32)
    labels = np.array([0] * 5 + [1] * 5 + [3] * 5 + [2] * 5)
    views = ["L"] * 10 + ["R"] * 10
    out = _match_view_labels(X, labels, views, ["L", "R"])
    assert out[:10].tolist() == labels[:10].tolist()
    assert out[10:15].tolist() == [1] * 5 and out[15:].tolist() == [0] * 5


def test_a_state_left_over_takes_a_new_number():
    from services.matched_view_clustering import _match_view_labels

    X = np.array([[0.0], [0.0], [1.0], [1.0], [5.0]], dtype=np.float32)
    labels = np.array([0, 0, 2, 2, 3])
    out = _match_view_labels(X, labels, ["L", "L", "R", "R", "R"], ["L", "R"])
    assert out.tolist()[:4] == [0, 0, 0, 0] and out.tolist()[4] == 1


def test_python_client_passes_the_order_scope(monkeypatch):
    from browser_client import BrowserClient as FiberBrowser

    sent = []
    fb = FiberBrowser.__new__(FiberBrowser)
    monkeypatch.setattr(FiberBrowser, "_post", lambda self, path, data=None, **k: sent.append((path, data)) or {})
    fb.set_cluster_settings(cluster_order_scope="per_panel")
    assert sent[-1] == ("/api/jupyter/settings", {"cluster_order_scope": "per-panel"})
    fb.cluster_matched_views([{"id": "a"}, {"id": "b"}], mode="separate", k=2)
    assert sent[-1][0] == "/api/cluster_matched_views" and sent[-1][1]["match_labels"] is True
    import pytest
    with pytest.raises(ValueError):
        fb.set_cluster_settings(cluster_order_scope="sideways")


def test_headless_figure_draws_a_3_1_3_sessions_diverging_orders_as_one_shared_order():
    """A session saved by 3.1.3 can hold two panels' orders that disagree; the figure engine draws them as the browser
    now does: the first panel's order in every panel of the fit, each panel its own with per-panel order or own fits."""
    from services.figure.tracks.reads import _shared_cluster_order
    fe = {
        'panels': [{'stateKey': 'A'}, {'stateKey': 'B'}],
        'clusterAssignments': {'A': {'a0': 0, 'a1': 1, 'a2': 2}, 'B': {'b0': 0, 'b1': 1, 'b2': 2, 'b3': 3}},
        'clusterOrder': {'A': [2, 0, 1], 'B': [0, 1, 3, 2]},
    }
    assert _shared_cluster_order(fe, 'A') == [2, 0, 1]
    # (A's order leads; B's own steps are kept where they don't contradict it: 3 still follows 1, as
    # stores/sharedClusterOrder.ts mergeChains.)
    assert _shared_cluster_order(fe, 'B') == [2, 0, 1, 3]
    assert _shared_cluster_order({**fe, 'clusterOrderScope': 'per-panel'}, 'B') == [0, 1, 3, 2]
    assert _shared_cluster_order({**fe, 'clusterLabelSpace': {'A': 'fit:1', 'B': 'fit:2'}}, 'B') == [0, 1, 3, 2]
    assert _shared_cluster_order({**fe, 'svSplits': {'B': {}}}, 'B') == [0, 1, 3, 2]


def test_matched_views_keep_the_first_requested_views_numbers_whatever_the_ids():
    from services.matched_view_clustering import matching_view_order

    views = [SimpleNamespace(id="reference"), SimpleNamespace(id="alternate")]
    assert matching_view_order(views) == ["reference", "alternate"]


def test_headless_render_takes_the_requested_cluster_order_scope(monkeypatch):
    """Codex round 1 #23: render(engine='headless', cluster_order_scope='per_panel') reached the engine as the
    session's own setting."""
    import inspect
    from services.figure import api as figure_api
    src = inspect.getsource(figure_api)
    assert 'overrides["clusterOrderScope"]' in src
    from services.figure.tracks.reads import _shared_cluster_order
    fe = {'panels': [{'stateKey': 'A'}, {'stateKey': 'B'}],
          'clusterAssignments': {'A': {'a': 0, 'b': 1}, 'B': {'c': 0, 'd': 1}},
          'clusterOrder': {'A': [1, 0], 'B': [0, 1]}}
    assert _shared_cluster_order({**fe, 'clusterOrderScope': 'per-panel'}, 'B') == [0, 1]
    assert _shared_cluster_order(fe, 'B') == [1, 0]


def test_a_sort_leaves_out_reads_hidden_in_the_panel():
    """Codex round 1 #11 (every analysis uses exactly the displayed reads): a read hidden with Hide read changed the
    sorted clusters' values, similarity centroids and projection map, for an unscoped panel too. Every sort path reads
    its labels through _cluster_assignments_for_sort and its reads through _sort_working_reads."""
    req = SortReadsRequest(dataset_ids=["ds"], cluster_assignments={"ds": {"r1": 0, "r2": 1, "hidden": 1}},
                           exclude_read_ids={"ds": ["hidden"]})
    assert fe._cluster_assignments_for_sort(None, req, "ds") == {"r1": 0, "r2": 1}
    # A hidden graph row drops its record's label (a graph run's labels are record keys).
    row = 'lift-cohort:v1 ["lib#0|m1/ccs","m1/ccs","abc:0",0,"primary"]'
    rec = 'lift-record:v1 ["lib#0|m1/ccs","m1/ccs","abc:0"]'
    req = SortReadsRequest(dataset_ids=["ds"], cluster_assignments={"ds": {rec: 0, "r2": 1}}, exclude_read_ids={"ds": [row]})
    assert fe._cluster_assignments_for_sort(None, req, "ds") == {"r2": 1}
    from services.analysis_query import AnalysisReadQuery
    query = SimpleNamespace(build_working_set=lambda state, ds: SimpleNamespace(reads=[{"id": "r1"}, {"id": "hidden"}]),
                            without_excluded=lambda ds, reads: AnalysisReadQuery.without_excluded(
                                SimpleNamespace(exclude_read_ids_by_dataset={"ds": ("hidden",)}), ds, reads))
    assert [r["id"] for r in fe._sort_working_reads(query, None, "ds")] == ["r1"]


def test_matched_view_panels_take_hidden_reads_out():
    """Codex round 1 #12: a comparison panel's hidden reads (Hide read) are never clustered."""
    from test_matched_view_clustering import FakeState, _two_state_reads, _view
    from models.requests import MatchedClusterRequest
    from services.matched_view_clustering import run_matched_views_endpoint
    state = FakeState({("ds1", "hap1"): _two_state_reads("a", 20, 20, (100, 140)),
                       ("ds1", "hap2"): _two_state_reads("b", 20, 20, (100, 140))})
    views = [_view("left", "hap1", [("ds1", "L1")], [(100, 140)]), _view("right", "hap2", [("ds1", "R1")], [(100, 140)])]
    views[0].panels[0].exclude_read_ids = ["a-open-0", "a-open-1"]
    out = run_matched_views_endpoint(state=state, req=MatchedClusterRequest(method="kmeans", k=2, mode="separate", views=views))
    left = out["results"]["L1"]["assignments"]
    assert "a-open-0" not in left and "a-open-1" not in left and "a-open-2" in left


def test_headless_shared_order_needs_one_order_for_all_panels():
    """Codex round 2 #10 and #15: pairwise agreement with a cycle, or a panel without an order (a partial
    cluster_order override), is not agreement: every panel draws one merged order."""
    from services.figure.tracks.reads import _orders_agree, _shared_cluster_order
    assert not _orders_agree([([0, 1], [0, 1]), ([1, 2], [1, 2]), ([2, 0], [0, 2])])
    assert _orders_agree([([0, 1], [0, 1]), ([1, 2], [1, 2]), ([0, 2], [0, 2])])
    fe = {"panels": [{"stateKey": "A"}, {"stateKey": "B"}],
          "clusterAssignments": {"A": {"a0": 0, "a1": 1, "a2": 2}, "B": {"b0": 0, "b1": 1, "b2": 2}},
          "clusterOrder": {"A": [2, 0, 1]}}
    assert _shared_cluster_order(fe, "A") == [2, 0, 1]
    assert _shared_cluster_order(fe, "B") == [2, 0, 1]


def test_a_fit_takes_the_reference_numbers_on_the_server():
    """Codex round 2 #1, #12: the server numbers a fit after the reference (nearest centroid, one-to-one; others new)
    and stores those numbers under the reference's fit id, so a Python render sees what the browser shows."""
    from models.requests import ClusterReference
    from services.clustering_endpoint import reference_label_map
    ref = ClusterReference(label_space="fit:1", centroids={0: [1, 1], 1: [0, 0], 2: [1, 0]}, next_id=3)
    assert reference_label_map(ref, {0: [0.1, 0], 1: [0.9, 1], 2: [1, 0.1]}) == {0: 1, 1: 0, 2: 2}
    two = ClusterReference(label_space="fit:1", centroids={0: [1, 1], 1: [0, 0]}, next_id=2)
    assert reference_label_map(two, {0: [0, 0], 1: [1, 1], 2: [0, 1]}) == {0: 1, 1: 0, 2: 2}
    assert reference_label_map(ref, {0: [0, 0, 0]}) == {}  # other features: not matched
    assert reference_label_map(None, {0: [0, 0]}) == {}
    from services.clustering_results import assemble_cluster_all_results
    datasets = {"b": SimpleNamespace(cluster_assignments={}, cluster_fit_id=None)}
    assemble_cluster_all_results(assignments={"b::r": 1}, dataset_read_ids={"b": ["r"]}, dataset_ids=["b"],
                                 dataset_read_stats={}, state=SimpleNamespace(get_dataset=datasets.get), fit_id="fit:1")
    assert datasets["b"].cluster_fit_id == "fit:1"


def test_cluster_all_endpoint_numbers_a_fit_after_its_reference():
    """Codex round 2 #12 through the real endpoint: a reference whose centroids are this fit's with the numbers
    swapped gives back the swapped numbers, stored under the reference's fit id; label_space alone names the fit."""
    from test_clustering_endpoint import FakeClusterState
    from models.domain import WorkingSet
    from models.requests import ClusterAllRequest
    from services.clustering_endpoint import run_cluster_all_endpoint

    class TwoPatterns(FakeClusterState):
        def build_working_set(self, dataset_id, chrom, start, end, spanning=False, min_footprints=0, **kwargs):
            reads = ([{"id": f"closed-{i}", "intervals": [[0, 30, 150]]} for i in range(6)]
                     + [{"id": f"open-{i}", "intervals": [[0, 30, -30]]} for i in range(6)])
            return WorkingSet(reads, total_overlapping=12, total_spanning=12, chrom=chrom, start=start, end=end)

    kw = dict(chrom='chr1', start=100, end=130, spanning=False)
    state = TwoPatterns()
    first = run_cluster_all_endpoint(state=state, req=ClusterAllRequest(method='kmeans', k=2, label_space='fit:own',
                                     peak_regions=[{'start': 105, 'end': 115}]), **kw)
    cents = {int(c): v for c, v in first['cluster_centroids'].items()}
    assert len(cents) == 2 and 'matched_label_space' not in first
    fit_ids = {getattr(d, 'cluster_fit_id', None) for d in state.datasets.values() if getattr(d, 'cluster_assignments', None)}
    assert fit_ids == {'fit:own'}
    a, b = sorted(cents)
    swapped = {a: cents[b], b: cents[a]}
    second = run_cluster_all_endpoint(state=state, req=ClusterAllRequest(method='kmeans', k=2, label_space='fit:new',
                                      reference={'label_space': 'fit:ref', 'centroids': swapped, 'next_id': 2},
                                      peak_regions=[{'start': 105, 'end': 115}]), **kw)
    assert second['matched_label_space'] == 'fit:ref' and second['label_map'] == {a: b, b: a}
    for key, result in first['results'].items():
        flipped = {r: {a: b, b: a}[c] for r, c in result['assignments'].items()}
        assert second['results'][key]['assignments'] == flipped
    fit_ids = {getattr(d, 'cluster_fit_id', None) for d in state.datasets.values() if getattr(d, 'cluster_assignments', None)}
    assert fit_ids == {'fit:ref'}


def test_renaming_comparison_views_keeps_their_numbers():
    """Codex round 2 #19: the reference view's numbers came from an offset over view ids sorted by name."""
    from test_matched_view_clustering import FakeState, _two_state_reads, _view
    from models.requests import MatchedClusterRequest
    from services.matched_view_clustering import run_matched_views_endpoint
    out = {}
    for names in (("reference", "alternate"), ("a", "b")):
        state = FakeState({("ds1", "hap1"): _two_state_reads("a", 20, 20, (100, 140)),
                           ("ds1", "hap2"): _two_state_reads("b", 20, 20, (100, 140))})
        views = [_view(names[0], "hap1", [("ds1", "L1")], [(100, 140)]), _view(names[1], "hap2", [("ds1", "R1")], [(100, 140)])]
        res = run_matched_views_endpoint(state=state, req=MatchedClusterRequest(method="kmeans", k=2, mode="separate", views=views))
        out[names] = res["results"]["L1"]["assignments"]
    assert out[("reference", "alternate")] == out[("a", "b")]


def test_render_similarity_uses_only_the_reads_drawn():
    """Codex round 2 #14: the shared order came from stored clusters even where a dataset drew no reads, and the
    per-dataset fallback ignored the drawn reads."""
    import services.render_endpoint as re_mod
    seen = {}

    def fake(state, ds, *a, read_ids=None, **k):
        seen[ds] = read_ids
        return {"cluster_order": {"A": [1, 0], "B": [0, 1]}[ds]}

    orig = re_mod.sort_similarity_for_dataset
    re_mod.sort_similarity_for_dataset = fake
    try:
        datasets = {ds: SimpleNamespace(cluster_assignments={"r": 0}, cluster_fit_id="f") for ds in ("A", "B")}
        state = SimpleNamespace(get_dataset=datasets.get)
        out = re_mod.shared_similarity_order(state, RenderRequest(use_clusters=True), ["A", "B"], "chr1", 0, 100, "s",
                                             drawn={"A": [], "B": ["b1"]})
    finally:
        re_mod.sort_similarity_for_dataset = orig
    assert "A" not in seen and seen["B"] == ["b1"]
    assert out == {"A": [0, 1], "B": [0, 1]}


def test_a_linked_sort_of_stored_clusterings_pools_only_one_fit():
    """Codex round 2 #20: Python sort_reads (linked by default) pooled two separate fits by cluster number."""
    datasets = {"A": SimpleNamespace(cluster_assignments={"a": 0}, cluster_fit_id="f1"),
                "B": SimpleNamespace(cluster_assignments={"b": 0}, cluster_fit_id="f2"),
                "C": SimpleNamespace(cluster_assignments={"c": 0}, cluster_fit_id="f1")}
    state = SimpleNamespace(get_dataset=datasets.get)
    req = SortReadsRequest(dataset_ids=["A", "B"], linked=True)
    assert fe._linked_only_within_one_fit(state, req, ["A", "B"]).linked is False
    assert fe._linked_only_within_one_fit(state, req, ["A", "C"]).linked is True
    sent = SortReadsRequest(dataset_ids=["A", "B"], linked=True, cluster_assignments={"A": {"a": 0}, "B": {"b": 0}})
    assert fe._linked_only_within_one_fit(state, sent, ["A", "B"]).linked is True
    # Codex round 3 #13: A, C (one fit) stay linked when B (another fit) is sorted with them; a clustering sent for one
    # dataset does not pool the others' stored ones with it.
    assert sorted(map(sorted, fe._fit_groups(state, req, ["A", "B", "C"]))) == [["A", "C"], ["B"]]
    partial = SortReadsRequest(dataset_ids=["A", "B"], linked=True, cluster_assignments={"A": {"a": 0}})
    assert sorted(map(sorted, fe._fit_groups(state, partial, ["A", "B"]))) == [["A"], ["B"]]


def test_cluster_all_keeps_its_scoped_analysis_decorator():
    """Codex round 3 #22: inserting reference_label_map moved @scoped_analysis off run_cluster_all_endpoint."""
    import inspect
    from services import clustering_endpoint as ce
    src = inspect.getsource(ce)
    assert "@scoped_analysis\ndef run_cluster_all_endpoint(" in src
    assert "@scoped_analysis\ndef reference_label_map(" not in src


def test_headless_merge_keeps_every_step_it_can():
    """Codex round 3 #1, #2 (twin of mergeChains): no panel is reversed by rebuilding the order from partial orders."""
    from services.figure.tracks.reads import _merge_chains
    assert _merge_chains([[1, 0], [2, 1], [0, 2]]) == [2, 1, 0]
    assert _merge_chains([[0, 1], [1, 2], [0, 3]]) == [0, 1, 2, 3]
