"""BrowserClient surfaces for the Feature hub (3.2, HUB_32 P3): request mapping, no server; the HUB_PARITY table."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from browser_client import BrowserClient

PARITY = Path(__file__).resolve().parents[1] / "browser" / "frontend" / "src" / "features" / "hub" / "hubParity.json"


class Recorder(BrowserClient):
    def __init__(self, snapshot=None, scans=None, datasets=None):
        self.url = "http://test"
        self.calls = []
        self.snapshot = snapshot or {}
        self.scans = scans or []
        self.datasets = datasets if datasets is not None else [{"id": "ds1", "label": "A"}, {"id": "ds2", "label": "B"}]

    def _get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params or {}))
        if endpoint == "/api/jupyter/settings":
            return {"settings": self.snapshot}
        if endpoint == "/api/scan/list":
            return {"scans": self.scans, "generation": 1}
        return {}

    def _post(self, endpoint, data=None, params=None):
        self.calls.append(("POST", endpoint, data or {}, params or {}))
        return {"success": True}

    def _hub_request(self, method, endpoint, body=None, params=None, timeout=120):
        # Hub requests (run_overlay since audit 63 C-14) recorded as the raw POST/GET they make.
        self.calls.append((method.upper(), endpoint, body or {}, params or {}))
        return {"success": True}

    def get_region(self):
        return {"chrom": "chr1", "start": 100, "end": 500}

    def get_datasets(self):
        return self.datasets

    def last(self):
        return self.calls[-1]


def test_set_hub_tab_posts_the_id_and_maps_hits_to_sets():
    c = Recorder()
    c.set_hub_tab("assoc")
    assert c.last()[:3] == ("POST", "/api/jupyter/settings", {"hub_tab": "assoc"})
    c.set_hub_tab("Hits")
    assert c.last()[2] == {"hub_tab": "sets"}
    c.set_hub_tab("overview")
    assert c.last()[2] == {"hub_tab": "overview"}
    c.set_hub_tab("footprints")  # a tab a later build registers
    assert c.last()[2] == {"hub_tab": "footprints"}
    with pytest.raises(ValueError, match="hub tab"):
        c.set_hub_tab("../x")
    c.set_browser_settings(hub_tab="combos")
    assert c.last()[2] == {"hub_tab": "combos"}


def test_get_hub_state_reads_the_synced_snapshot():
    hub = {"tab": "sets", "active": "sets", "workspace_flag": True, "tabs": [{"id": "sets", "meta_locus": "ok"}]}
    assert Recorder(snapshot={"hub": hub}).get_hub_state() == hub
    assert Recorder().get_hub_state() == {}


def test_a_replayed_snapshot_restores_the_hub_tab():
    c = Recorder()
    c.apply_browser_settings({"hub": {"tab": "hits"}, "reversed": False}, apply_peak_rules=False)
    body = [call for call in c.calls if call[1] == "/api/jupyter/settings"][-1][2]
    assert body["hub_tab"] == "sets"


def test_get_feature_sets_merges_scan_sets_and_the_browser_sets():
    scans = [{"scanId": "s1", "label": "scan one", "sets": [
        {"setId": "s1:fp", "typeId": "fp.class", "type": {"plural": "Footprint classes"}, "count": 12}]}]
    snapshot = {"hub": {"sets": [
        {"set_id": "browser:peaks", "type_id": "peaks.peak", "label": "Peaks", "count": 3, "producer": "browser"},
        {"set_id": "s1:fp", "type_id": "fp.class", "label": "dup", "count": 1, "producer": "scan"}]}}
    sets = Recorder(snapshot=snapshot, scans=scans).get_feature_sets()
    assert sets == [
        {"set_id": "s1:fp", "type_id": "fp.class", "label": "Footprint classes", "source": "scan", "scan_id": "s1", "scan_label": "scan one", "count": 12},
        {"set_id": "browser:peaks", "type_id": "peaks.peak", "label": "Peaks", "source": "browser", "scan_id": None, "count": 3},
    ]


def test_query_hits_maps_scope_filters_sort_and_paging():
    c = Recorder()
    c.query_hits()
    method, endpoint, body, _ = c.last()
    assert (method, endpoint) == ("POST", "/api/hub/hits/query")
    assert body["scope"] == {"kind": "view", "chrom": "chr1", "start": 100, "end": 500}
    assert body["sort"] == {"key": "locus", "dir": "asc"} and body["offset"] == 0 and body["limit"] == 100
    assert body["providers"] == [] and body["hiddenSets"] == [] and body["typeFilter"] == ""

    c.query_hits(scope="genome", filters={"min_prevalence": 0.2, "type_filter": "fp.class", "shared_only": True,
                                          "score_filters": [{"name": "q", "op": "<=", "value": 0.05}]},
                 sort="prevalence", offset=200, limit=1000)
    body = c.last()[2]
    assert body["scope"] == {"kind": "genome"}
    assert body["minPrevalence"] == 0.2 and body["typeFilter"] == "fp.class" and body["sharedOnly"] is True
    assert body["scoreFilters"] == [{"name": "q", "op": "<=", "value": 0.05}]
    assert body["sort"] == {"key": "prevalence", "dir": "desc"} and body["offset"] == 200 and body["limit"] == 500

    c.query_hits(scope=("chr2", 10, 20), filters={"minStrength": 3})
    body = c.last()[2]
    assert body["scope"] == {"kind": "view", "chrom": "chr2", "start": 10, "end": 20} and body["minStrength"] == 3
    c.query_hits(scope={"kind": "genes", "genes": ["eve"]})
    assert c.last()[2]["scope"] == {"kind": "genes", "genes": ["eve"]}
    with pytest.raises(ValueError, match="unknown hub filters"):
        c.query_hits(filters={"prevalence": 1})
    with pytest.raises(ValueError, match="scope"):
        c.query_hits(scope="everywhere")


def test_run_overlay_maps_loci_and_defaults_observations_to_every_dataset_at_the_view():
    c = Recorder()
    loci = [{"chrom": "chr1", "start": 120, "end": 180, "anchor": 150, "strand": "-"}]
    c.run_overlay(loci, layer="nucleosome", align="anchor", flank=500, bin_bp=10, seed="s")
    method, endpoint, body, _ = c.last()
    assert (method, endpoint) == ("POST", "/api/hub/overlay")
    assert body["loci"] == loci and body["layer"] == "nucleosome" and body["align"] == "anchor"
    assert body["flank"] == 500 and body["binBp"] == 10 and body["seed"] == "s" and body["pileMax"] == 400
    assert body["observations"] == [
        {"obsId": "ds1", "datasetId": "ds1", "label": "A", "kind": "linear", "chrom": "chr1", "start": 100, "end": 500},
        {"obsId": "ds2", "datasetId": "ds2", "label": "B", "kind": "linear", "chrom": "chr1", "start": 100, "end": 500},
    ]
    c.run_overlay(loci, observations=[{"obsId": "x", "datasetId": "ds2"}])
    assert c.last()[2]["observations"] == [{"obsId": "x", "datasetId": "ds2"}] and "binBp" not in c.last()[2]
    with pytest.raises(ValueError, match="loci"):
        c.run_overlay([])


def test_figure_passes_tracks_to_the_headless_engine_and_refuses_them_for_the_browser_engine(monkeypatch):
    sent = {}

    class Resp:
        status_code = 400
        headers = {"content-type": "application/json"}

        def json(self):
            return {"error": "Plots, Gallery, Quantify, Feature hub and analysis-panel charts are drawn by the browser"}

    class Session:
        def post(self, url, json=None, timeout=None):
            sent.update(url=url, body=json)
            return Resp()

    c = Recorder()
    monkeypatch.setattr(c, "_http_session", lambda: Session())
    with pytest.raises(RuntimeError, match="drawn by the browser"):
        c.figure(tracks=["axis", "hub"])
    assert sent["url"].endswith("/api/render") and sent["body"]["tracks"] == ["axis", "hub"]
    with pytest.raises(ValueError, match="tracks"):
        c.figure(tracks=["hub"], engine="browser")


def test_the_hub_parity_table_names_only_real_client_methods():
    table = {k: v for k, v in json.loads(PARITY.read_text(encoding="utf-8")).items() if not k.startswith("_")}
    assert {"overview", "sets", "combos", "assoc", "overlay"} <= set(table)
    for tab, row in table.items():
        assert row.get("methods") or row.get("twin") or row.get("refusal"), tab
        for name in row.get("methods") or []:
            assert callable(getattr(BrowserClient, name, None)), f"{tab}: BrowserClient.{name} does not exist"


def test_the_hub_parity_table_has_no_open_rows():
    """HUB_32 P8: with the hub on by default, every tab has a real method, a twin or a tested refusal; no row is still
    "planned"."""
    table = {k: v for k, v in json.loads(PARITY.read_text(encoding="utf-8")).items() if not k.startswith("_")}
    open_rows = [f"{tab}.{key}" for tab, row in table.items() for key, value in row.items()
                 if isinstance(value, str) and value.strip().lower().startswith("planned")]
    assert open_rows == []


# ---------- one selection (HUB_32 P2): select_classes, get_feature_selection, clear_feature_selection ----------

def test_select_classes_maps_refs_rows_and_hub_hits_to_feature_selection():
    c = Recorder()
    c.select_classes([{"kind": "fp-class", "source": "job1", "id": "fam3", "datasetId": "ds1"}])
    method, endpoint, body, _ = c.last()
    assert (method, endpoint) == ("POST", "/api/jupyter/settings")
    assert body == {"feature_selection": {"mode": "replace", "refs": [{"kind": "fp-class", "source": "job1", "id": "fam3", "dataset_id": "ds1"}]}}
    # A get_classes() row (its refs), a query_hits() row and a bare hub hit, added.
    row = {"key": "k", "refs": [{"kind": "fp-class", "source": "job1", "id": "fam5", "dataset_id": "ds1"},
                                {"kind": "fp-class", "source": "job1", "id": "fam5", "dataset_id": "ds2"}]}
    hit_row = {"source": "scan", "setId": "hub:s1:fp", "hit": {"hitId": "h1", "chrom": "chr1", "start": 10, "end": 20}}
    c.select_classes([row, hit_row, {"setId": "browser:peaks:r1", "hitId": "p1"}], mode="add")
    sel = c.last()[2]["feature_selection"]
    assert sel["mode"] == "add"
    assert [r.get("id") or r.get("hit_id") for r in sel["refs"]] == ["fam5", "fam5", "h1", "p1"]
    assert sel["refs"][2]["set_id"] == "hub:s1:fp" and sel["refs"][2]["chrom"] == "chr1"
    assert sel["refs"][3] == {"set_id": "browser:peaks:r1", "hit_id": "p1"}
    # A ref read back from get_feature_selection() goes back in as it is (its hub_hit kept).
    back = {"kind": "nuc-geometry", "source": "browser:nuc-geometry:p", "id": "geometry:G1", "hub_hit": {"setId": "browser:nuc-geometry:p"}}
    c.select_classes(back, mode="remove")
    assert c.last()[2] == {"feature_selection": {"mode": "remove", "refs": [back]}}
    with pytest.raises(ValueError, match="mode"):
        c.select_classes([], mode="toggle")
    with pytest.raises(ValueError, match="kind, source and id"):
        c.select_classes([{"kind": "fp-class"}])


def test_clear_feature_selection_sends_an_explicit_empty_replace():
    c = Recorder()
    c.clear_feature_selection()
    assert c.last()[:3] == ("POST", "/api/jupyter/settings", {"feature_selection": {"mode": "replace", "refs": []}})
    c.set_browser_settings(feature_selection={"mode": "replace", "refs": []})
    assert c.last()[2] == {"feature_selection": {"mode": "replace", "refs": []}}


def test_get_feature_selection_reads_the_hub_snapshot_and_a_snapshot_replays_it():
    sel = {"refs": [{"kind": "fp-class", "source": "job1", "id": "fam3", "dataset_id": "ds1"}], "classes": [{"short": "FP3"}],
           "hits": [{"set_id": "browser:fp-class:job1", "hit_id": "fp-class:job1:fam3", "has_states": True}],
           "not_here": 0, "not_combinable": 1, "peaks": 2, "unresolved": 0}
    assert Recorder(snapshot={"hub": {"selection": sel}}).get_feature_selection() == sel
    empty = Recorder().get_feature_selection()
    assert empty["refs"] == [] and empty["peaks"] == 0 and empty["unresolved"] == 0
    c = Recorder()
    c.apply_browser_settings({"hub": {"tab": "sets", "selection": sel}}, apply_peak_rules=False)
    body = [call for call in c.calls if call[1] == "/api/jupyter/settings"][-1][2]
    assert body["feature_selection"] == {"mode": "replace", "refs": sel["refs"]}


def test_state_ref_sends_a_hub_entry_only_with_a_state_spec_as_the_browser_does():
    assert "hub_hit" not in BrowserClient._state_ref({"kind": "fp-tfsite", "source": "hub:s:fp", "id": "h1", "hub_hit": {"setId": "hub:s:fp"}})
    ref = BrowserClient._state_ref({"kind": "peaks-peak", "source": "browser:peaks:r", "id": "p", "hubHit": {"setId": "browser:peaks:r", "stateSpec": {"kind": "open"}}})
    assert ref["hub_hit"]["stateSpec"] == {"kind": "open"}
