"""Graph carriers (3.2): the BrowserClient surface (request mapping, no server), its documentation, the drift table
between the browser's actions and the client's methods, the defaults shared by the card and the server, and the
graph figure refusal."""
from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest

from browser_client import BrowserClient
from services.graph_panel import carriers as gcar

ROOT = Path(__file__).resolve().parents[1]
REG = {"id": "g1", "revisions": {"package": "p", "graph": "g", "db": "d", "maps": "m"},
       "maps": [{"target": "grch38_chr3", "source": "mat_chr3"}],
       "bindings": [{"key": "grch38_chr3", "path": {"contig": "chr3"}}, {"key": "mat_chr3", "path": {"contig": "chr3_MATERNAL"}}]}
FID = "ins:grch38_chr3:1099-1100:abcdef123456"
STATUS = {"feature": {"id": FID, "bp": 310, "contig": "chr3"},
          "observations": [{"dataset": "L"}, {"dataset": "N"}, {"dataset": "Z"}], "reads": [
    {"dataset": "L", "id": "r1", "aid": "r1#a", "path": "mat_chr3", "hap": "MAT", "status": "carrier"},
    {"dataset": "L", "id": "r2", "aid": "r2#a", "path": "pat_chr3", "hap": "PAT", "status": "non-carrier"},
    {"dataset": "N", "id": "r3", "aid": "r3", "path": "grch38_chr3", "hap": None, "status": "not covering"}]}

# Browser action (features/graphPanel/carriers) -> BrowserClient method. A public method of the section without a
# row fails below; so does a row without a method.
GRAPH_CARRIERS_PARITY = {
    "graph_features": "/api/graph/features (the graph's insertions in a window)",
    "carrier_status": "/api/graph/carriers (menu Carriers, the card's counts)",
    "quantify_window": "Quantify this insertion… (the card's table: /api/graph/quantify + the engine twin)",
    "select_carriers": "Carriers › Select carriers / Add carriers / Select non-carriers",
    "filter_carriers": "Carriers › Keep only carriers / non-carriers; a bar's link back",
    "clear_carrier_filter": "Carriers › Clear the carrier filter",
    "split_by_carrier": "Carriers › Split by carrier",
    "set_graph_quant": "the card's part, comparison, measures, options, axis toggle; open / close",
    "get_graph_quant": "the card's saved settings (session frontend.graphQuant)",
    "graph_figure": "refused: graph panels are drawn by the browser",
}


class Recorder(BrowserClient):
    def __init__(self):
        self.url = "http://test"
        self.calls = []

    def _get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params or {}))
        if endpoint == "/api/graph/registrations":
            return {"registrations": [REG]}
        if endpoint == "/api/jupyter/settings":
            return {"settings": {"spanning_only": True, "graph_quant": {"settings": {"axis": "bp"}}}}
        return {}

    def _post(self, endpoint, data=None, params=None):
        self.calls.append(("POST", endpoint, data or {}))
        return {"success": True}

    def _post_json_or_raise(self, path, body, timeout=1800):
        self.queries = getattr(self, "queries", []) + [path.partition("?")[2]]
        path = path.partition("?")[0]
        self.calls.append(("POST", path, body))
        if path == "/api/graph/carriers":
            return STATUS
        if path == "/api/graph/quantify":
            return {"result": {"cells": []}, "tsv": "measure", "profile": {}}
        return {"features": [{"id": FID}]}

    def get_region(self):
        return {"chrom": "chr3", "start": 1000, "end": 2000}

    def posted(self, path):
        return [c[2] for c in self.calls if c[0] == "POST" and c[1] == path]


def test_every_graph_carrier_method_is_on_the_client_in_the_table_and_documented():
    doc = (ROOT / "docs" / "jupyter-api.md").read_text(encoding="utf-8")
    for name in GRAPH_CARRIERS_PARITY:
        assert callable(getattr(BrowserClient, name, None)), name
        assert f"`{name}(" in doc, name
    src = inspect.getsource(BrowserClient)
    section = src.split("# ---------- Graph carriers and Quantify on graph bounds (3.2 graph-panel interactions) ----------", 1)[1] \
        .split("# ---------- end of the graph carriers (3.2) section ----------", 1)[0]
    added = set(re.findall(r"\n    def ([a-z][a-z0-9_]*)\(", section))
    assert added <= set(GRAPH_CARRIERS_PARITY), sorted(added - set(GRAPH_CARRIERS_PARITY))


def test_features_carriers_and_quantify_map_to_the_graph_endpoints_with_the_spanning_checkbox():
    c = Recorder()
    assert c.graph_features("chr3:1,000-2,000", min_bp=300) == [{"id": FID}]
    body = c.posted("/api/graph/features")[-1]
    assert body == {"registration_id": "g1", "revisions": REG["revisions"], "target": "grch38_chr3", "start": 1000, "end": 2000, "min_bp": 300}
    c.carrier_status(FID, junction=200)
    body = c.posted("/api/graph/carriers")[-1]
    assert body["feature"] == FID and body["options"] == {"junction": 200, "spanning": True}   # the browser's checkbox
    c.carrier_status({"contig": "chr3", "position": 1100}, spanning=False)
    assert c.posted("/api/graph/carriers")[-1]["feature"] == {"position": 1100, "target": "grch38_chr3"}
    df = c.carrier_status(FID, as_dataframe=True)
    assert list(df["status"]) == ["carrier", "non-carrier", "not covering"]
    q = c.quantify_window(bounds={"graph": {"feature": FID, "part": "junction", "axis": "bp"}}, measures="graph:opening", seed=3)
    body = c.posted("/api/graph/quantify")[-1]
    assert body["compute"] is True and body["comparison"] == "carriers-datasets" and body["measures"] == ["graph:opening"]
    assert body["options"]["part"] == "junction" and body["options"]["axis"] == "bp" and body["spec"]["seed"] == 3
    assert q["tsv"] == "measure"
    with pytest.raises(ValueError, match="Unknown graph option"):
        c.carrier_status(FID, bogus=1)
    with pytest.raises(ValueError, match="only 'graph'"):
        c.quantify_window(bounds={"graph": {"feature": FID}, "window": [1, 2]})


def test_graph_requests_carry_the_read_policy_like_graph_reads():
    c = Recorder()
    c._read_policy = {"hide_uncalled": False, "include_duplicates": True}
    c.carrier_status(FID, spanning=False)
    q = c.queries[-1]
    assert "hide_uncalled=false" in q and "include_duplicates=true" in q
    c.quantify_window(bounds={"graph": {"feature": FID}})
    assert "hide_uncalled=false" in c.queries[-1]
    c2 = Recorder()
    c2.carrier_status(FID, spanning=False)
    # The server's defaults but the browser's Spanning reads only (this Recorder's settings): one read snapshot, as
    # the browser's graph requests carry it (audit 63 D-8).
    assert c2.queries[-1] == ("spanning=true" if (c2.get_browser_settings() or {}).get("spanning_only") else "")
    c3 = Recorder()
    c3._read_policy = {"min_fp_quality": 80}
    c3.carrier_status(FID, spanning=False)
    assert "min_fp_quality=80" in c3.queries[-1]   # footprint quality too (it decides the calls the threshold counts)
    c3.quantify_window(bounds={"graph": {"feature": FID}})
    assert "min_fp_quality=80" in c3.queries[-1]


def test_graph_quantify_takes_min_footprints_like_quantify_window():
    """quantify_window(min_footprints=...) on graph bounds sends it, as the linear path does (-1: all reads)."""
    c = Recorder()
    c.quantify_window(bounds={"graph": {"feature": FID}}, min_footprints=10)
    assert "min_footprints=10" in c.queries[-1]
    c.quantify_window(bounds={"graph": {"feature": FID}}, min_footprints=-1)
    assert "min_footprints=-1" in c.queries[-1] and "hide_uncalled=false" in c.queries[-1]
    c.quantify_window(bounds={"graph": {"feature": FID}})
    assert "min_footprints" not in c.queries[-1]   # the server's default (5)


def test_every_evaluated_dataset_is_in_an_operation_even_with_no_matching_reads():
    c = Recorder()
    c.select_carriers(FID)
    reads = c.posted("/api/jupyter/settings")[-1]["graph_carriers"]["reads"]
    # N has no carriers and Z no rows at all: their panels are cleared, not left as they were.
    assert reads == {"L": {"MAT": ["r1"]}, "N": {}, "Z": {}}


def test_browser_operations_carry_the_server_read_sets():
    c = Recorder()
    c.select_carriers(FID, which="non-carriers", mode="add")
    op = c.posted("/api/jupyter/settings")[-1]["graph_carriers"]
    assert op == {"op": "select", "which": ["non-carrier"], "mode": "add", "reads": {"L": {"PAT": ["r2"]}, "N": {}, "Z": {}}, "feature": FID}
    c.filter_carriers(FID)
    assert c.posted("/api/jupyter/settings")[-1]["graph_carriers"]["reads"] == {"L": {"MAT": ["r1"]}, "N": {}, "Z": {}}
    c.clear_carrier_filter()
    assert c.posted("/api/jupyter/settings")[-1]["graph_carriers"] == {"op": "clear"}
    c.split_by_carrier(FID)
    op = c.posted("/api/jupyter/settings")[-1]["graph_carriers"]
    assert op["op"] == "split" and op["by_status"] == {"carrier": {"L": {"MAT": ["r1"]}}, "non-carrier": {"L": {"PAT": ["r2"]}}}
    c.set_graph_quant(axis="bp", feature=FID, open=True, junction=200)
    op = c.posted("/api/jupyter/settings")[-1]["graph_carriers"]
    assert op["settings"] == {"axis": "bp", "junction": 200} and op["open"] is True and op["feature"] == FID
    assert op["registration_id"] == "g1" and op["revisions"] == REG["revisions"] and op["bp"] == 310
    assert c.get_graph_quant() == {"settings": {"axis": "bp"}}
    with pytest.raises(ValueError):
        c.set_graph_quant(axis="log")
    with pytest.raises(ValueError):
        c.select_carriers(FID, which="everyone")


def test_graph_figures_are_refused_with_a_message_naming_the_numbers():
    with pytest.raises(NotImplementedError, match="drawn by the browser") as exc:
        Recorder().graph_figure()
    assert "quantify_window(bounds={'graph'" in str(exc.value)
    from services.figure.api import BROWSER_ONLY_TRACKS
    assert {"graph", "graph-view", "carriers"} <= BROWSER_ONLY_TRACKS


def test_the_card_and_the_server_share_every_default():
    ts = (ROOT / "browser/frontend/src/features/graphPanel/carriers/store.ts").read_text(encoding="utf-8")
    block = ts.split("export const DEFAULT_GRAPH_QUANT_SETTINGS: GraphQuantSettings = Object.freeze({", 1)[1].split("})", 1)[0]
    pairs = dict(re.findall(r"(\w+): ('[^']*'|\[[^\]]*\]|[\d.]+|true|false)", block))
    want = {k: v for k, v in gcar.DEFAULTS.items() if k != "spanning"}   # spanning: the toolbar checkbox
    for k, v in want.items():
        raw = pairs.get(k)
        assert raw is not None, f"{k} missing from the card's defaults"
        got = raw.strip("'") if raw.startswith("'") else raw == "true" if raw in ("true", "false") else float(raw)
        assert got == (v if isinstance(v, (str, bool)) else float(v)), k
    assert re.findall(r"'([^']+)'", pairs["measures"]) == list(gcar.DEFAULT_MEASURES)
    assert pairs["comparison"].strip("'") == gcar.COMPARISONS[0]


def test_graph_carriers_and_quantify_take_the_calls_read_filters():
    """Audit 63 Codex m2 #3: carrier_status(read_filters=...) on a graph insertion posted to a bare URL (the dispatch
    consumed them), and the spanning option came from the settings, not the call's snapshot."""
    from urllib.parse import parse_qs
    c = Recorder()
    rf = {"min_footprints": -1, "min_fp_quality": 150, "signal_filters": {"requireDetectable": True}, "spanning": False}
    c.carrier_status(FID, read_filters=rf)
    q = {k: v[0] for k, v in parse_qs(c.queries[-1]).items()}
    assert q["min_footprints"] == "-1" and q["hide_uncalled"] == "false" and q["min_fp_quality"] == "150"
    assert '"requireDetectable":true' in q["signal_filters"] and "spanning" not in q
    assert c.posted("/api/graph/carriers")[-1]["options"]["spanning"] is False      # the snapshot's, not the settings'
    c.quantify_window(bounds={"graph": {"feature": FID, "read_filters": {"min_footprints": 10}}})
    q = {k: v[0] for k, v in parse_qs(c.queries[-1]).items()}
    assert q["min_footprints"] == "10" and q["spanning"] == "true"
    assert c.posted("/api/graph/quantify")[-1]["options"]["spanning"] is True and "read_filters" not in c.posted("/api/graph/quantify")[-1]["options"]
