"""BrowserClient's State rules methods (Find > State rules, HUB_32 P5b): the requests each sends (no server), the
anchor forms, the rule-set forms, the tab setter's body (accepted by the server's settings model) and figure_states.

The live round trip on the demo BAM is in tests/test_state_rules_live.py.
"""
from __future__ import annotations

import json

import pytest

from browser_client import BrowserClient

RULES = {"name": "Test", "states": [{"id": "bound", "label": "Bound", "window": {"from": -20, "to": 20}}]}
GENES = [{"id": "g1", "name": "G1", "chrom": "chrS", "start": 1200, "end": 2200, "strand": "-"},
         {"id": "g2", "name": "G2", "chrom": "chrS", "start": 1500, "end": 2500, "strand": "+"}]


class Client(BrowserClient):
    def __init__(self, browser=None):
        self.url = "http://test"
        self.calls = []
        self.browser = browser or {}

    def _hub_request(self, method, path, body=None, params=None, timeout=120):
        self.calls.append((method, path, json.loads(json.dumps(body)) if body is not None else None))
        if path == "/api/state_rules/default":
            return {"rules": {"name": "default", "states": []}}
        if path == "/api/state_rules/load":
            return {"rules": RULES}
        if path == "/api/state_rules/anchors":
            return {"anchors": [{"id": "site:chrS:5:.", "kind": "site", "chrom": "chrS", "pos": 5, "strand": ".", "label": "s", "gene": None}]}
        if path == "/api/state_rules/label":
            return {"table": [], "tsv": "anchor\n", "rows": [{"read": "r1"}], "layers": {"dsA": ["st_bound"]}, "mode": "rules"}
        return {}

    def _post(self, endpoint, data=None, params=None):
        self.calls.append(("post", endpoint, data))
        return {"success": True}

    def get_region(self):
        return {"chrom": "chrS", "start": 1000, "end": 3000}

    def get_genes(self, chrom=None, start=None, end=None):
        self.calls.append(("get", "/api/genes", {"chrom": chrom, "start": start, "end": end}))
        return GENES

    def get_hub_state(self):
        return {"state_rules": self.browser}

    def get_datasets(self):
        return [{"id": "dsA"}, {"id": "dsB"}]


def body(c, path):
    return [b for m, p, b in c.calls if p == path][-1]


def test_label_states_sends_rules_tss_anchors_of_genes_in_view_and_options(tmp_path):
    c = Client()
    out = c.label_states(RULES, "tss", datasets=["dsA"], joint=["a", "b"], out_tsv=str(tmp_path / "t.tsv"))
    b = body(c, "/api/state_rules/label")
    assert b["rules"] == RULES and b["layers"] is True and b["dataset_ids"] == ["dsA"] and b["joint"] == ["a", "b"]
    # TSS: the first base on the gene's strand (end - 1 on '-').
    assert [(a["pos"], a["strand"], a["kind"]) for a in b["anchors"]] == [(1500, "+", "tss"), (2199, "-", "tss")]
    assert (tmp_path / "t.tsv").read_text() == "anchor\n" and out["mode"] == "rules"


def test_anchor_forms_genes_names_tes_paths_and_dicts():
    c = Client()
    c.quantify_states(RULES, "tss+tes")
    kinds = [(a["kind"], a["pos"]) for a in body(c, "/api/state_rules/label")["anchors"]]
    assert kinds == [("tes", 1200), ("tss", 1500), ("tss", 2199), ("tes", 2499)]
    assert body(c, "/api/state_rules/label")["layers"] is False
    c.quantify_states(RULES, ["G1"])
    assert [a["gene"] for a in body(c, "/api/state_rules/label")["anchors"]] == ["G1"]
    c.quantify_states(RULES, "/data/sites.bed")
    assert body(c, "/api/state_rules/anchors") == {"path": "/data/sites.bed"}
    c.quantify_states(RULES, [{"chrom": "chrS", "pos": 7.9, "strand": "+"}, {"chrom": "", "pos": 1}])
    assert body(c, "/api/state_rules/label")["anchors"] == [
        {"id": "site:chrS:7:+", "kind": "site", "chrom": "chrS", "pos": 7, "strand": "+", "label": "site:chrS:7:+", "gene": None}]


def test_rules_forms_current_default_and_path():
    c = Client({"rules": RULES})
    c.get_read_states(None, [{"chrom": "chrS", "pos": 1}])
    assert body(c, "/api/state_rules/label")["rules"] == RULES and body(c, "/api/state_rules/label")["rows"] is True
    c = Client()
    c.quantify_states(None, [{"chrom": "chrS", "pos": 1}])
    assert body(c, "/api/state_rules/label")["rules"] == {"name": "default", "states": []}
    c.quantify_states("/x/mine.staterules.json", [{"chrom": "chrS", "pos": 1}])
    assert body(c, "/api/state_rules/load") == {"path": "/x/mine.staterules.json"}
    assert c.get_read_states(RULES, [{"chrom": "chrS", "pos": 1}]) == [{"read": "r1"}]


def test_set_state_rules_body_is_accepted_by_the_settings_model():
    from models.requests import JupyterBrowserSettingsRequest
    c = Client()
    c.set_state_rules(RULES, anchors="picked", kinds=["tes", "bogus"], genes=["G1"], bed="/b.bed", table="/t.tsv", run=True,
                      wait=False)
    sent = body(c, "/api/jupyter/settings")
    run = sent["state_rules"].pop("run")
    assert run.startswith("py-")   # a request id the browser answers (get_state_rules()['run_request'])
    assert sent == {"state_rules": {"rules": RULES, "anchorMode": "picked", "kinds": ["tes"], "pickedGenes": ["G1"],
                                    "bedPath": "/b.bed", "tablePath": "/t.tsv"}}
    sent["state_rules"]["run"] = run
    JupyterBrowserSettingsRequest(**sent)
    with pytest.raises(ValueError, match="anchors must be"):
        c.set_state_rules(anchors="everywhere")
    assert Client({"rules": RULES, "anchor_mode": "genes"}).get_state_rules()["anchor_mode"] == "genes"


def test_write_state_bam_and_clear_layers_requests():
    c = Client()
    c.write_state_bam("/out/labelled.bam", RULES, [{"chrom": "chrS", "pos": 9, "strand": "-"}])
    b = body(c, "/api/state_rules/write_bam")
    assert b["output"] == "/out/labelled.bam" and b["anchors"][0]["strand"] == "-"
    c.clear_state_layers()
    assert ("post", "/api/state_rules/clear_layers", {}) in c.calls


def test_figure_states_labels_turns_the_layers_on_and_draws():
    c = Client()
    seen = {}
    c.set_display_settings = lambda **kw: seen.setdefault("toggles", kw)
    c.figure = lambda **kw: seen.setdefault("figure", kw) or "image"
    c.figure_states(RULES, [{"chrom": "chrS", "pos": 1}], chrom="chrS", start=1, end=500, format="png")
    assert body(c, "/api/state_rules/label")["layers"] is True
    assert seen["toggles"] == {"enabled_mod_types": {"st_bound": True}}
    assert seen["figure"] == {"chrom": "chrS", "start": 1, "end": 500, "format": "png"}


def test_hub_requests_carry_the_clients_read_policy():
    """3.2 hub analyses (label_states, get_read_states, quantify_states, run_association, run_differential ...) go
    through _hub_request: the client's read policy rides on the URL as the browser's read filters do (3.1.3)."""
    seen = {}

    class Response:
        status_code = 200

        def json(self):
            return {"ok": True}

    class Session:
        def get(self, url, **kw):
            seen.update(kw.get("params") or {}, _url=url)
            return Response()

        post = get

    c = BrowserClient.__new__(BrowserClient)
    c.url = "http://test"
    c._http_session = lambda: Session()
    c._read_policy = {"hide_uncalled": False, "include_qcfail": True, "min_fp_quality": 80}
    c._hub_request("post", "/api/state_rules/label", {}, params={"include_qcfail": "false"})
    assert seen["hide_uncalled"] == "false" and seen["min_fp_quality"] == 80
    assert seen["include_qcfail"] == "false"   # the call's own value wins
    seen.clear()
    c._read_policy = {"hide_uncalled": True}
    c._hub_request("post", "/api/features/states", {}, params={"min_footprints": -1})
    assert seen["hide_uncalled"] == "false" and seen["min_footprints"] == -1   # -1 is All reads, whatever the policy
    seen.clear()
    c._read_policy = {}
    c._hub_request("get", "/api/hub/state")
    # No policy set: the call rule at the browser's default (Min footprints 5; audit 63 B-H11, Codex r2 H2), nothing else.
    assert set(seen) == {"_url", "min_footprints"} and seen["min_footprints"] == 5


def test_hub_requests_carry_max_gap_and_spanning_through_the_session():
    """Audit 63 merge: every hub request goes through the client's session, which puts the whole read policy on the
    URL (_install_read_policy), Max gap and Spanning reads only included."""
    import requests
    seen = {}

    class Response:
        status_code = 200

        def json(self):
            return {"ok": True}

    c = BrowserClient.__new__(BrowserClient)
    c.url = "http://test"
    c._read_policy = {"max_terminal_gap": 200, "spanning": True}
    session = requests.Session()

    def request(method, url, params=None, json=None, **kw):
        seen.update(params or {}, _url=url)
        return Response()
    session.request = request
    from browser_client import _install_read_policy
    c._session = _install_read_policy(session, c)
    c._hub_request("post", "/api/state_rules/label", {})
    assert seen["max_terminal_gap"] == "200" and seen["spanning"] == "true" and seen["min_footprints"] == 5


def test_an_inherited_spanning_policy_sends_the_view_and_reaches_graph_options():
    """Merge audit 63 Codex r1 #6: set_read_policy(spanning=True) once; a State request without its own spanning
    still sends the view the server needs to apply it, and graph carriers use the client's spanning over the
    browser's checkbox."""
    c = BrowserClient.__new__(BrowserClient)
    c._read_policy = {"spanning": True}
    c.get_region = lambda: {"chrom": "chr1", "start": 100, "end": 900}
    body = {}
    params = c._state_rules_filters(body)
    assert body["view"] == [100, 900] and "spanning" not in params      # the session puts spanning on the URL
    body = {}
    c._state_rules_filters(body, region={"chrom": "chr1", "start": 5, "end": 50})
    assert body["view"] == [5, 50]
    body = {}
    c._state_rules_filters(body, spanning=False)
    assert "view" not in body                                            # the call's own wins
    c.get_browser_settings = lambda: {"spanning_only": False}
    assert c._graph_options({})["spanning"] is True
    assert c._graph_options({"spanning": False})["spanning"] is False
    c._read_policy = {}
    assert c._graph_options({})["spanning"] is False                     # the browser's checkbox
    body = {}
    c._state_rules_filters(body)
    assert "view" not in body
