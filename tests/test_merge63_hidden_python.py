"""Merge audit 63 Codex r2 #2/#7/#14/#16: the Python client's Combinations and Differential leave out the reads hidden
with Hide read (an explicit map or the browser's), class prevalence is over the reads left, a split read's segment id
goes with its read, and feature states carry the Spanning view."""
from __future__ import annotations

from test_browser_client_hub32 import Hub

STATES = {"features": [{"kind": "fp-class", "source": "j", "id": "A", "dataset_id": "dsA", "datasets": ["dsA"],
                        "label": "A", "members": {"dsA": 1}, "evaluated": {"dsA": 2}}],
          "by_dataset": {"dsA": {"r1": "1", "r2": "0"}}}
REF = [{"kind": "fp-class", "source": "j", "id": "A", "dataset_id": "dsA"}]


def test_combinations_leave_out_hidden_reads_and_their_counts():
    c = Hub({"post /api/features/states": STATES})
    full = c.get_combinations(REF, density_match="off")
    assert full["byDataset"]["dsA"]["prevalence"][0]["fraction"] == 0.5
    out = c.get_combinations(REF, density_match="off", hidden_reads={"dsA": ["r1"]})
    assert out["byDataset"]["dsA"]["reads"] == 1
    assert out["byDataset"]["dsA"]["prevalence"][0] == {"members": 0, "evaluated": 1, "fraction": 0.0}
    c.get_feature_selection = lambda: {"hidden_reads": {"dsA": ["r1"]}}
    assert c.get_combinations(REF, density_match="off", hidden_reads="browser")["byDataset"]["dsA"]["reads"] == 1


def test_segment_ids_go_with_their_read():
    from services.class_combinations import without_hidden_reads
    st = {"features": [], "by_dataset": {"d": {"r1_1": "1", "r1_2": "0", "r10": "1"}}}
    assert set(without_hidden_reads(st, {"d": ["r1"]})["by_dataset"]["d"]) == {"r10"}


def test_differential_sends_hidden_reads():
    c = Hub({"post /api/plots/differential": {"rows": []}})
    c.run_differential("dsA", "dsB", REF, hidden_reads={"dsA": ["r1"]})
    assert c.sent("post", "/api/plots/differential")[0][2]["hidden_reads"] == {"dsA": ["r1"]}
    c.run_differential("dsA", "dsB", REF)
    assert "hidden_reads" not in c.sent("post", "/api/plots/differential")[1][2]


def test_feature_states_carry_the_spanning_view():
    c = Hub({"post /api/features/states": STATES})
    c.get_feature_states(REF, params={"spanning": "true"}, view={"chrom": "chrS", "start": 10, "end": 90})
    assert c.sent("post", "/api/features/states")[-1][2]["view"] == {"chrom": "chrS", "start": 10, "end": 90}
    c.get_feature_states(REF, params={"spanning": "true"})            # no view given: the client's region
    assert c.sent("post", "/api/features/states")[-1][2]["view"] == {"chrom": "chrS", "start": 1000, "end": 3000}
    c.get_feature_states(REF, params={"spanning": "false"}, view={"chrom": "chrS", "start": 10, "end": 90})
    assert "view" not in c.sent("post", "/api/features/states")[-1][2]


def test_differential_and_association_send_the_spanning_view():
    """Codex 321 r1 (Python): with Spanning on in the client policy, Differential and association send the view."""
    c = Hub({"post /api/plots/differential": {"rows": []}, "post /api/hub/assoc/jobs": {"job_id": "a1", "status": "complete"}})
    c.set_read_policy(spanning=True)
    c.run_differential("dsA", "dsB", REF)
    assert c.sent("post", "/api/plots/differential")[-1][2]["view"] == {"chrom": "chrS", "start": 1000, "end": 3000}
    c.set_read_policy(spanning=False)
    c.run_differential("dsA", "dsB", REF)
    assert "view" not in c.sent("post", "/api/plots/differential")[-1][2]


def test_a_threshold_on_the_url_is_not_overridden_by_an_all_reads_policy():
    """Codex 321 r1 #5 (shared): a Min footprints on the request URL decides the uncalled rule; the client's All reads
    policy adds no hide_uncalled=false over it."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.set_read_policy(min_footprints=-1)
    url, params, _ = c._with_read_policy("/api/x?min_footprints=5", {}, None)
    assert "hide_uncalled" not in params and "min_footprints" not in params


def test_graph_options_take_the_calls_read_filters_over_the_client_policy():
    """Codex 321 r1 (Python): set_read_policy(spanning=False) then read_filters={"spanning": True} sends spanning True
    in the body, as on the URL (one snapshot)."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.set_read_policy(spanning=False)
    assert c._graph_options({}, {"spanning": True})["spanning"] is True
    assert c._graph_options({"spanning": False}, {"spanning": True})["spanning"] is False   # the call's option first


def test_variants_snapshot_keeps_all_reads_after_an_earlier_threshold():
    """Codex 321 r2 #9: set_read_policy(min_footprints=10) then (hide_uncalled=False) is All reads for Variants too."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c._settings_snapshot = lambda: {}
    c.set_read_policy(min_footprints=10)
    c.set_read_policy(hide_uncalled=False)
    r = c._variants_reads()
    assert r["min_footprints"] == -1 and r["hide_uncalled"] is False
    assert c._variants_reads(min_footprints=7)["min_footprints"] == 7      # a call's own threshold still wins
