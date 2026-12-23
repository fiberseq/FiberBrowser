"""Graph carriers use exactly the displayed reads (owner's rule; coordinator, 9 Dec): a read hidden by Min footprints
gives no evidence and no carrier count, through the HTTP route (/api/graph/carriers, the filters on the URL as the
browser sends them) and through Python (BrowserClient.carrier_status). A synthetic native BAM: two reads carry the
same 60 bp insertion; one has 8 footprint calls, the other 2. Only the graph registration is stubbed (no graph
package here); the read loading, filtering and evidence are the real paths."""
from __future__ import annotations

from array import array
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from browser_client import BrowserClient
from conftest import auth_headers

J = 5000   # the insertion's boundary


def _bam(tmp_path):
    import pysam
    path = str(tmp_path / "ins.bam")
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrQ", "LN": 20000}]}
    well = [("ns", array("I", [1 + 140 * k for k in range(8)])), ("nl", array("I", [120] * 8))]
    under = [("ns", array("I", [100, 700])), ("nl", array("I", [147, 147]))]
    with pysam.AlignmentFile(path, "wb", header=header) as out:
        for name, tags in (("called8", well), ("called2", under)):
            r = pysam.AlignedSegment(out.header)
            r.query_name, r.reference_id, r.reference_start, r.mapping_quality = name, 0, J - 600, 60
            r.query_sequence = "ACGT" * 315
            r.cigarstring = "600M60I600M"
            for k, v in tags:
                r.set_tag(k, v)
            out.write(r)
    pysam.index(path)
    return path


@pytest.fixture
def app(standalone_app, tmp_path, monkeypatch):
    import server as srv
    import routers.graph_panel as rgp
    from models.domain import Dataset
    from plugins import init_context
    from services.graph_panel import carriers as gcar
    from services.graph_panel import reads as greads
    from services.graph_panel import service
    from state import runtime_state
    from state.browser_state import BrowserState
    from state.runtime_state import set_browser_state
    st = BrowserState(None)
    st.drop_short_terminal_footprints = False
    ds = Dataset("nat", [_bam(tmp_path)], "nat", data_type="bam")
    ds.available_layers = {"footprint": True, "nuc": True}
    st.datasets["nat"] = ds
    st.dataset_order.append("nat")
    reg = SimpleNamespace(id="reg1", revisions={}, binding=lambda target: {"path": {"contig": "chrQ"}})
    feat = {"target": "t", "hi": J, "bp": 60, "paths": {}}

    async def ready():
        return SimpleNamespace(available=True)

    async def resolve(*a, **k):
        return feat
    monkeypatch.setattr(service, "ensure_ready", ready)
    monkeypatch.setattr(rgp, "_registration", lambda rid: reg)
    monkeypatch.setattr(rgp, "_checked", lambda body, reg: None)
    monkeypatch.setattr(gcar, "parse_feature", lambda f: ("t", J, J, None))
    monkeypatch.setattr(gcar, "resolve", resolve)
    monkeypatch.setattr(greads, "read_bindings", lambda state, reg: [{"dataset_id": "nat", "kind": "native", "label": "nat",
                                                                       "paths": {"t": "chrQ"}}])
    previous, previous_runtime = srv.state, runtime_state._state
    srv.state = st
    set_browser_state(st)
    init_context(st)
    try:
        yield TestClient(standalone_app, headers=auth_headers())
    finally:
        srv.state = previous
        set_browser_state(previous_runtime)
        init_context(previous)


BODY = {"registration_id": "reg1", "feature": {"id": "x"}, "options": {}}


def _ids(reply):
    return {r["id"] for r in reply["reads"]}


def test_the_route_counts_only_the_reads_min_footprints_keeps(app):
    default = app.post("/api/graph/carriers", json=BODY).json()            # no value: the browser's default, 5
    assert _ids(default) == {"called8"}, default
    assert sum(sum(ob["counts"].values()) for ob in default["observations"]) == 1
    every = app.post("/api/graph/carriers?min_footprints=0", json=BODY).json()
    assert _ids(every) == {"called8", "called2"}
    statuses = {r["id"]: r["status"] for r in every["reads"]}
    assert statuses["called2"] == statuses["called8"]        # the same evidence once shown
    stricter = app.post("/api/graph/carriers?min_footprints=10", json=BODY).json()
    assert _ids(stricter) == set()


class _Session:
    def __init__(self, http):
        self.http, self.headers = http, {}

    def get(self, url, **kw):
        kw.pop("timeout", None)
        return self.http.get(url, **kw)

    def post(self, url, **kw):
        kw.pop("timeout", None)
        return self.http.post(url, **kw)


def test_python_carrier_status_follows_min_footprints(app):
    c = BrowserClient.__new__(BrowserClient)
    c.url, c.token = "", None
    c._session = _Session(app)
    c._graph_body = lambda feature, registration=None: dict(BODY)
    assert _ids(c.carrier_status("ins:t:5000")) == {"called8"}
    assert _ids(c.carrier_status("ins:t:5000", min_footprints=0)) == {"called8", "called2"}
    c._read_policy = {"hide_uncalled": False}      # set_read_policy: All reads, including uncalled
    assert _ids(c.carrier_status("ins:t:5000")) == {"called8", "called2"}


def test_g4_4_the_displayed_cohort_decides_what_is_counted(app):
    """Codex audit 63 G4 #4: the graph card ignored Hide read and Keep only; a hidden carrier was still counted."""
    every = "/api/graph/carriers?min_footprints=0"
    assert _ids(app.post(every, json=dict(BODY, hidden_reads={"nat": ["called2"]})).json()) == {"called8"}
    assert _ids(app.post(every, json=dict(BODY, read_ids={"nat": ["called2"]})).json()) == {"called2"}
    assert _ids(app.post(every, json=dict(BODY, read_ids={"nat": []})).json()) == set()          # an empty subset
    assert _ids(app.post(every, json=dict(BODY, read_ids={"other": []})).json()) == {"called8", "called2"}
    assert app.post(every, json=dict(BODY, hidden_reads=["called2"])).status_code >= 400


def test_g4_4_python_carrier_status_reads_the_browsers_hidden_reads(app):
    c = BrowserClient.__new__(BrowserClient)
    c.url, c.token = "", None
    c._session = _Session(app)
    c._graph_body = lambda feature, registration=None: dict(BODY)
    c.get_feature_selection = lambda: {"hidden_reads": {"nat": ["called8"]}}
    c._browser_variants_state = lambda: {}
    assert _ids(c.carrier_status("ins:t:5000", min_footprints=0)) == {"called2"}
    assert _ids(c.carrier_status("ins:t:5000", min_footprints=0, hidden_reads={})) == {"called8", "called2"}
    assert _ids(c.carrier_status("ins:t:5000", min_footprints=0, hidden_reads={}, read_ids={"nat": ["called8"]})) == {"called8"}


def test_g5_8_python_graph_cohort_reads_the_target_contig_for_either_feature_form():
    """Codex audit 63 G5 #8: Python's default panel subset needed a feature dict with 'contig'; an insertion id
    dropped it."""
    c = BrowserClient.__new__(BrowserClient)
    c._get = lambda path, **k: {"registrations": [{"id": "reg1", "bindings": [{"key": "t", "path": {"contig": "chrQ"}}]}]}
    c._browser_variants_state = lambda: {"read_scope": {"nat": {"read_ids": ["called8"], "chrom": "chrQ"},
                                                        "other": {"read_ids": ["x"], "chrom": "chr9"}}}
    c.get_feature_selection = lambda: {"hidden_reads": {"nat": ["called2"]}}
    for feature in ("ins:t:4999-5000:abc", {"target": "t", "position": 5000}):
        out = c._graph_cohort({"registration_id": "reg1", "feature": feature}, None, None)
        # (a Keep only on another chromosome is its panel's read set too: any chromosome, as the Variants paths;
        # Codex audit 63 batch 4 final cycle)
        assert out == {"read_ids": {"nat": ["called8"], "other": ["x"]}, "hidden_reads": {"nat": ["called2"]}}, feature


def test_g7_18_python_keep_only_carriers_reads_past_the_subset_it_replaces(app):
    """Codex audit 63 G7 #18: filter_carriers kept the panel's previous Keep only (as Select does)."""
    c = BrowserClient.__new__(BrowserClient)
    c.url, c.token = "", None
    c._session = _Session(app)
    c._graph_body = lambda feature, registration=None: dict(BODY)
    c._graph_target_contig = lambda body: "t"
    c.get_feature_selection = lambda: {"hidden_reads": {"nat": ["h1"]}}
    c._browser_variants_state = lambda: {"read_scope": {"nat": {"read_ids": ["called8"], "chrom": "t"}}}
    c._graph_carriers_op = lambda payload: {}
    bodies = []
    post = c._post
    c._post = lambda path, body, *a, **k: bodies.append(body) or post(path, body, *a, **k)
    status = {"feature": {"id": "x"}, "observations": [], "reads": []}
    c.carrier_status = (lambda real: lambda *a, **k: (bodies.append(k), status)[1])(c.carrier_status)
    c.select_carriers("ins:t:5000")
    c.filter_carriers("ins:t:5000")
    sel, kept = bodies
    assert sel.get("read_ids") is None and kept.get("read_ids") == {}, bodies
    c.filter_carriers("ins:t:5000", read_ids={"nat": ["called2"]})
    assert bodies[-1]["read_ids"] == {"nat": ["called2"]}
