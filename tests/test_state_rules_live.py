"""State rules on the real server app and the tracked demo BAM (Find > State rules, HUB_32 P5b).

Through BrowserClient (the FastAPI app behind Starlette's TestClient): the engine's input, labelling with the
illustrative rules (which are not tuned to any data) at two neutral gene anchors, the per-read states, the state layers
on the reads, the hub's per-read states for a state-rule hit (what Combinations reads), joint states, rule-set files,
anchor tables, the meta-locus refusal, writing the state layers into a BAM and reading that BAM back as precomputed.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from browser_client import BrowserClient, HubRequestError
from conftest import auth_headers

DEMO_BAM = Path(__file__).resolve().parents[1] / "browser" / "data" / "demo" / "napa_ddda.bam"
CHROM = "chr19"
# Two neutral genes over the demo reads (they span 47,514,487-47,518,985): one per strand.
GENES = [
    {"id": "GENEP", "name": "GENEP", "chrom": CHROM, "start": 47_515_400, "end": 47_517_400, "strand": "+"},
    {"id": "GENEM", "name": "GENEM", "chrom": CHROM, "start": 47_515_000, "end": 47_517_900, "strand": "-"},
]

pytestmark = [pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM browser/data/demo/napa_ddda.bam missing")]


class _Session:
    def __init__(self, http):
        self.http, self.headers = http, {}

    def _call(self, method, url, **kw):
        kw.pop("timeout", None)
        return getattr(self.http, method)(url, **kw)

    def get(self, url, **kw):
        return self._call("get", url, **kw)

    def post(self, url, **kw):
        return self._call("post", url, **kw)


class AppClient(BrowserClient):
    def __init__(self, http):
        self.url, self.token = "", None
        self._session = _Session(http)


@pytest.fixture
def app(standalone_app, tmp_path, monkeypatch):
    import server as srv
    from plugins import init_context
    from state import runtime_state
    from state.browser_state import BrowserState
    from state.runtime_state import set_browser_state
    monkeypatch.setenv("FIBERBROWSER_STATE_RULES_DIR", str(tmp_path / "layers"))
    previous, previous_runtime = srv.state, runtime_state._state
    state = BrowserState(None, None, None, None)
    state.add_dataset("demo", str(DEMO_BAM), "demo")
    srv.state = state
    set_browser_state(state)
    init_context(state)
    try:
        client = AppClient(TestClient(standalone_app, headers=auth_headers()))
        client.state_obj = state
        yield client
    finally:
        srv.state = previous
        set_browser_state(previous_runtime)
        init_context(previous)


def _anchors():
    from services import state_rules as sr
    return sr.anchors_from_genes(GENES, ["tss", "tes"])


def _rules():
    from services import state_rules as sr
    return sr.ILLUSTRATIVE_RULES


def test_label_states_on_the_demo_gives_real_shares_and_layers(app):
    out = app.label_states(_rules(), _anchors(), joint=["tss:chr19:47515400:+", "tss:chr19:47517899:-"])
    assert out["mode"] == "rules" and out["datasets"] == ["demo"]
    table = out["table"]
    assert len(table) == 4 * 3
    # Not vacuous: every state is evaluated on many reads, and some share is strictly between 0 and 1.
    assert all(r["n"] > 100 for r in table if r["anchor"].startswith("tss")), table
    assert any(0 < r["share"] < 1 for r in table if r["share"] is not None)
    for r in table:
        if r["n"]:
            assert r["lo"] <= r["share"] <= r["hi"]
    assert out["tsv"].splitlines()[0].startswith("anchor\tanchor_kind")
    assert len(out["tsv"].splitlines()) == 1 + len(table)
    assert out["joint"] and sum(j["total"] for j in out["joint"]) > 100
    # The layers are dataset layers, and the read loader puts them on the reads.
    assert sorted(out["layers"]["demo"]) == ["st_body_footprint", "st_nf_promoter", "st_promoter_bound"][:len(out["layers"]["demo"])] or out["layers"]["demo"]
    ds = app.state_obj.datasets["demo"]
    assert ds.derived_layers["st_promoter_bound"]["kind"] == "state-rules"
    reads = app._get("/api/reads/compact", params={"chrom": CHROM, "start": 47_515_000, "end": 47_516_000, "dataset_id": "demo",
                                                   "include_layers": "true", "max_reads": 400})["reads"]
    assert any((r.get("layers") or {}).get("st_promoter_bound", {}).get("intervals") for r in reads)
    assert app.clear_state_layers()["removed"]
    assert "st_promoter_bound" not in ds.derived_layers


def test_the_tabs_input_through_the_python_engine_equals_label(app):
    """The tab runs the TypeScript engine on /api/state_rules/input; the server's label is the Python engine on the same."""
    from services import state_rules as sr
    inp = app._hub_request("post", "/api/state_rules/input", {"rules": _rules(), "anchors": _anchors()})
    assert inp["reads"] and inp["precomputed"] == {}
    mine = sr.run(inp, _rules())
    out = app.quantify_states(_rules(), _anchors())
    assert mine["table"] == out["table"]
    rows = app.get_read_states(_rules(), _anchors())
    assert rows == mine["rows"]


def test_hub_states_for_a_state_rule_hit_match_the_rows(app):
    """Combinations / Associate / Differential read a state-rule hit's per-read states through /api/features/states."""
    anchor = _anchors()[0]
    rows = app.get_read_states(_rules(), [anchor])
    hit = {"setId": "browser:state-rules:" + anchor["id"], "hitId": f"state:{anchor['id']}:promoter_bound", "typeId": "state.rule",
           "chrom": CHROM, "start": anchor["pos"] - 100, "end": anchor["pos"] + 100, "anchor": anchor["pos"], "label": "Promoter-bound",
           "datasets": ["demo"], "stateSpec": {"kind": "state-rule", "rules": _rules(), "anchor": anchor, "state": "promoter_bound"}}
    res = app._hub_request("post", "/api/features/states", {"features": [
        {"kind": "state-rule", "source": hit["setId"], "id": hit["hitId"], "hub_hit": hit}]})
    got = {k: v for k, v in res["by_dataset"]["demo"].items() if v != "."}
    want = {r["read"]: r["states"]["promoter_bound"] for r in rows if r["states"]["promoter_bound"] != "."}
    assert got == want and set(got.values()) == {"0", "1"}


def test_rule_files_anchor_tables_and_refusals(app, tmp_path):
    saved = app._hub_request("post", "/api/state_rules/save", {"path": str(tmp_path / "mine"), "rules": _rules()})
    assert saved["path"].endswith("mine.staterules.json") and json.loads(Path(saved["path"]).read_text())["schema"] == "fiberbrowser.state_rules.v1"
    assert app._hub_request("post", "/api/state_rules/load", {"path": saved["path"]})["rules"] == _rules()
    # A rule-set path works as `rules` in the client methods.
    assert app.quantify_states(saved["path"], _anchors()[:1])["table"]
    bed = tmp_path / "sites.bed"
    bed.write_text(f"{CHROM}\t47515990\t47516011\tsite1\t0\t+\n")
    anchors = app._hub_request("post", "/api/state_rules/anchors", {"path": str(bed)})["anchors"]
    assert anchors == [{"id": f"site:{CHROM}:47516000:+", "kind": "site", "chrom": CHROM, "pos": 47516000, "strand": "+", "label": "site1", "gene": None}]
    assert app.quantify_states(_rules(), str(bed))["table"]
    with pytest.raises(HubRequestError, match="meta-locus"):
        app.quantify_states(_rules(), [{"chrom": "meta:demo", "pos": 100, "strand": "+"}])
    with pytest.raises(HubRequestError, match="No anchors"):
        app.quantify_states(_rules(), [])
    with pytest.raises(HubRequestError, match="No such file"):
        app._hub_request("post", "/api/state_rules/load", {"path": str(tmp_path / "missing.json")})


def test_write_state_bam_round_trips_as_precomputed(app, tmp_path):
    out = app.write_state_bam(str(tmp_path / "labelled.bam"), _rules(), _anchors())
    assert out["reads"] > 100 and out["reads_with_layer"]["promoter_bound"] > 0
    import pysam
    with pysam.AlignmentFile(out["path"]) as bam:
        co = bam.header.to_dict()["CO"]
        assert any(c.startswith("MA-TYPES:v1:") and "st_promoter_bound" in c for c in co)
        tagged = [r for r in bam.fetch(CHROM, 47_515_000, 47_516_000) if r.has_tag("XS")]
        assert tagged and any("promoter_bound" in r.get_tag("XS") for r in tagged)
        assert any(";st_promoter_bound.:" in r.get_tag("MA") for r in tagged)
    st = app.state_obj
    st.add_dataset("labelled", out["path"], "labelled")
    res = app.label_states(_rules(), _anchors(), datasets=["labelled"])
    assert res["mode"] == "precomputed" and res["precomputed"]["labelled"]["promoter_bound"] == "st_promoter_bound"
    assert res["layers"] == {}
    row = next(r for r in res["table"] if r["state"] == "promoter_bound" and r["anchor"].startswith("tss"))
    assert row["n"] > 100 and 0 < row["k"]
    # Writing over the dataset's own BAM, and labelling a BAM that already carries the layers, are refused.
    with pytest.raises(HubRequestError, match="new file"):
        app.write_state_bam(str(DEMO_BAM), _rules(), _anchors(), dataset="demo")
    with pytest.raises(HubRequestError, match="already carry"):
        app.write_state_bam(str(tmp_path / "again.bam"), _rules(), _anchors(), dataset="labelled")


def test_precomputed_bam_gives_the_rules_table_for_every_state(app, tmp_path):
    """Every state, including an absence (read from the rules: it leaves no layer), matches the rules on the same reads."""
    out = app.write_state_bam(str(tmp_path / "every.bam"), _rules(), _anchors())
    app.state_obj.add_dataset("every", out["path"], "every")
    pre = app.quantify_states(_rules(), _anchors(), datasets=["every"])
    rules = app.quantify_states(_rules(), _anchors(), datasets=["demo"])
    assert pre["mode"] == "precomputed" and "nf_promoter" not in pre["precomputed"]["every"]
    by = {(r["anchor"], r["state"]): (r["k"], r["n"]) for r in rules["table"]}
    for r in pre["table"]:
        k, n = by[(r["anchor"], r["state"])]
        assert r["n"] == n, r
        # The writer maps molecular calls to the reference itself: allow a read or two at a call's edge.
        assert abs(r["k"] - k) <= max(2, n // 200), (r, k)


def test_layers_reach_every_read_path_and_sessions_skip_their_cache_bundle(app):
    app.label_states(_rules(), _anchors()[:2])
    got = app._get("/api/reads/compact_all", params={"chrom": CHROM, "start": 47_515_000, "end": 47_516_000, "dataset_id": "demo",
                                                     "include_layers": "true"})
    reads = ((got.get("datasets") or {}).get("demo") or {}).get("reads") or []
    assert any((r.get("layers") or {}).get("st_promoter_bound", {}).get("intervals") for r in reads)
    from services.session_files import derived_bundle_paths
    ds = app.state_obj.datasets["demo"].to_dict()
    assert any(m.get("kind") == "state-rules" for m in ds["derived_layers"].values())
    assert derived_bundle_paths(ds) == []


def test_anchors_far_apart_are_refused_with_the_fiberhmm_command(app):
    far = [{"chrom": CHROM, "pos": 47_516_000, "strand": "+"}, {"chrom": CHROM, "pos": 44_000_000, "strand": "+"}]
    with pytest.raises(HubRequestError, match="fiberhmm-label-states"):
        app.quantify_states(_rules(), far)


def test_figure_states_draws_a_real_headless_figure(app):
    img = app.figure_states(_rules(), _anchors()[:1], chrom=CHROM, start=47_515_000, end=47_516_500, format="png", max_reads=60)
    assert img is not None


def test_state_rules_follow_the_read_filters(app, tmp_path):
    """3.2 State rules read the reads the read track shows (3.1.3): Min footprints from the request, Spanning reads
    only over the view the tab ran in, and the BAM export writes only those reads."""
    body = {"rules": _rules(), "anchors": _anchors()}
    n = lambda **p: len(app._hub_request("post", "/api/state_rules/input", body, params=p)["reads"])  # noqa: E731
    at0, at20 = n(min_footprints=0), n(min_footprints=20)
    assert 0 < at20 < at0
    assert n() == n(min_footprints=5) and at20 <= n() <= at0          # no value: the browser's default, 5
    # Spanning reads only: relative to the view the run names (no view: every read covering the windows).
    view = [47_515_300, 47_517_500]
    spanning = len(app._hub_request("post", "/api/state_rules/input", {**body, "view": view},
                                    params={"min_footprints": 0, "spanning": "true"})["reads"])
    assert 0 < spanning < at0
    assert len(app._hub_request("post", "/api/state_rules/input", {**body, "view": view}, params={"min_footprints": 0})["reads"]) == at0
    # The labelled BAM holds the reads shown: fewer at a higher threshold, and none below it.
    wrote = {}
    for mf in (0, 20):
        out = app._hub_request("post", "/api/state_rules/write_bam", {**body, "output": str(tmp_path / f"mf{mf}.bam")},
                               params={"min_footprints": mf})
        wrote[mf] = out["reads"]
    assert 0 < wrote[20] < wrote[0]
    from services.bam_tags import record_footprint_count
    import pysam
    with pysam.AlignmentFile(str(tmp_path / "mf20.bam")) as bam:
        primaries = [r for r in bam.fetch(CHROM) if not (r.is_secondary or r.is_supplementary)]
    assert primaries and all(record_footprint_count(r) >= 20 for r in primaries)


def test_state_bam_export_refuses_a_footprint_quality_gate(app, tmp_path):
    """The export evaluates each record's MA calls without a per-call quality gate: with Min footprint quality set it
    is refused with a message rather than written differently from what the view shows."""
    with pytest.raises(HubRequestError, match="Min footprint quality"):
        app._hub_request("post", "/api/state_rules/write_bam", {"rules": _rules(), "anchors": _anchors(),
                                                                 "output": str(tmp_path / "q.bam")}, params={"min_fp_quality": 30})
    assert not (tmp_path / "q.bam").exists()
