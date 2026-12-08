"""The metaprofiles' relative axis band in headless figures (services/figure/tracks/relative_axis.py), the twin of the
browser's band under the metaprofile (windowQuant/relativeAxisBand.ts): the row grows by the band, the plot keeps its
height, and nothing of the axis is drawn over the curves; the figure option, the notebook settings and the Python
client's switches."""
from __future__ import annotations

import base64
import copy
import json
import re
from types import SimpleNamespace

import pytest

import headless_figure_data as hfd
from services.figure.data import DataCache
from services.figure.defaults import default_metaprofile
from services.figure.spec import FigureSpec, PanelSpec, TrackSpec, _merge_defaults
from services.figure.surface import SvgSurface
from services.figure.tracks import TrackContext, load_all, module_for
from services.figure.tracks import relative_axis as ra

CHROM, START, END = "chr1", 1000, 2000
REL_CENTRE = {"mode": "relative", "anchor": "centre", "gene": None, "position": None}


def _ctx(fe=None, *, reversed_=False):
    dataset = {"id": "ds", "label": "DS", "color": "#3b82f6", "available_layers": {"nuc": True, "tf": True}, "derived_layers": {}}
    state = SimpleNamespace(datasets={}, orthogonal_tracks=[], fasta=None, plasmid_sequences={}, chroms=[])
    merged = _merge_defaults({**(fe or {}), "isReversed": reversed_})
    panel = PanelSpec(id="ds", dataset_id="ds", state_key="ds", label="DS", color="#3b82f6", dataset=dataset, tracks=[])
    spec = FigureSpec(chrom=CHROM, start=START, end=END, width=1000, panels=[panel], fe=merged, source="session")
    return TrackContext(state, spec, panel, DataCache(state, spec), 1000)


def _meta(axis=None):
    comp = default_metaprofile([{"id": "ds", "available_layers": {"nuc": True, "tf": True}}])
    fe = {"compositeTracks": [comp]}
    if axis is not None:
        fe["windowQuant"] = {"axis": axis}
    ctx = _ctx(fe)
    ctx.data.get(("reads-view", "ds", None) + ctx.region, lambda: {"reads": [], "pool": [], "use_server_meta": True, "zoomed_out": False})
    ctx.data.get(("composite.profile", "ds", ("nuc", "tf"), (), None) + ctx.region, lambda: {
        "mod": [], "fire": [], "rules": {}, "layers": {"nuc": [0.0, 0.5, 1.0, 0.5], "tf": [0.2, 0.1, 0.0, 0.0]}})
    return ctx, TrackSpec(f"composite-{comp['id']}", None, comp)


def _draw(ctx, track):
    load_all()
    module = module_for(track.type)
    height = module.measure(ctx, track)
    surface = SvgSurface(ctx.width, max(1, height))
    module.draw(surface, ctx, track, height)
    return height, surface.to_bytes().decode()


def _ys(svg: str, tag: str) -> list[float]:
    if tag == "polyline":
        return [float(p.split(",")[1]) for pts in re.findall(r'<polyline points="([^"]+)"', svg) for p in pts.split()]
    if tag == "line":
        return [float(v) for m in re.findall(r"<line ([^>]*)/>", svg) for v in re.findall(r'\by[12]="([^"]+)"', m)]
    return [float(v) for v in re.findall(r'<text [^>]*\by="([^"]+)"', svg)]


# --- layout ---------------------------------------------------------------------------------------------------

def test_the_row_grows_by_the_band_and_the_plot_keeps_its_height():
    ctx0, track = _meta()
    h0, svg0 = _draw(ctx0, track)
    ctx1, track1 = _meta(REL_CENTRE)
    h1, svg1 = _draw(ctx1, track1)
    assert h0 == 40 and h1 == 40 + ra.ROW_H
    # The curves are where they were (the plot's own height), all above the band.
    assert _ys(svg1, "polyline") == _ys(svg0, "polyline")
    assert max(_ys(svg1, "polyline")) <= 40
    # Everything the axis draws (baseline, ticks, labels) is in the band [40, 60].
    axis_lines = [y for y in _ys(svg1, "line") if y not in _ys(svg0, "line")]
    assert axis_lines and min(axis_lines) >= 40 and max(axis_lines) <= h1
    texts = sorted(set(_ys(svg1, "text")) - set(_ys(svg0, "text")))
    assert texts and min(texts) - 9 * 0.72 >= 40 and max(texts) <= h1
    assert ">0</text>" in svg1 and ">bp from the view centre</text>" in svg1


def test_the_band_height_is_a_parameter_and_ruler_false_leaves_it_out():
    ctx, track = _meta({**REL_CENTRE, "rulerHeight": 30})
    assert _draw(ctx, track)[0] == 70
    ctx, track = _meta({**REL_CENTRE, "rulerHeight": 400})
    assert _draw(ctx, track)[0] == 40 + ra.ROW_MAX
    ctx, track = _meta({**REL_CENTRE, "ruler": False})
    assert _draw(ctx, track)[0] == 40
    ctx, track = _meta({"mode": "genome"})
    assert _draw(ctx, track)[0] == 40


def test_no_band_when_the_anchor_does_not_resolve_or_on_a_meta_locus():
    ctx, track = _meta({"mode": "relative", "anchor": "position", "position": None})
    assert _draw(ctx, track)[0] == 40
    assert ra.resolve_anchor({"anchor": "site"}, CHROM, START, END, []) is None


# --- anchors and ticks (twins of axisFrame.ts / niceTicks.ts; relativeAxisBand.test.ts checks the same numbers) -----

def test_anchors_like_resolve_anchor():
    genes = [{"id": "GP", "name": "GP", "chrom": CHROM, "start": 1450, "end": 3000, "strand": "+"},
             {"id": "GM", "name": "GM", "chrom": CHROM, "start": 0, "end": 1600, "strand": "-"}]
    assert ra.resolve_anchor({"anchor": "tss", "gene": None}, CHROM, START, END, genes) == {"pos": 1450, "strand": "+", "name": "TSS of GP"}
    assert ra.resolve_anchor({"anchor": "tss", "gene": "GM"}, CHROM, START, END, genes) == {"pos": 1599, "strand": "-", "name": "TSS of GM"}
    assert ra.resolve_anchor({"anchor": "gene-end", "gene": "GM"}, CHROM, START, END, genes)["pos"] == 0
    assert ra.resolve_anchor({"anchor": "centre"}, CHROM, START, END, [])["pos"] == 1500
    assert ra.resolve_anchor({"anchor": "tss", "gene": None}, CHROM, START, END, []) is None


def test_ticks_match_the_browser():
    # The same case as relativeAxisBand.test.ts ('the ticks'): view 1000-2000, 1000 px, no gutter, anchor 1500 (+).
    a = {"pos": 1500, "strand": "+", "name": "view centre"}
    assert [(round(t["x"], 2), t["label"]) for t in ra.ticks(START, END, False, a, 1000, 0)] == [
        (200.0, "-300"), (300.0, "-200"), (400.0, "-100"), (500.0, "0"), (600.0, "+100"), (700.0, "+200"), (800.0, "+300"), (900.0, "+400")]
    m = {"pos": 1500, "strand": "-", "name": "TSS of GM"}
    labels = [t["label"] for t in ra.ticks(START, END, False, m, 1000, 0)]
    assert labels[0].startswith("+") and labels[-1].startswith("-") and "0" in labels
    assert ra.tick_label(1500) == "+1,500" and ra.tick_label(-2000) == "-2,000" and ra.tick_label(0) == "0"


# --- option, notebook settings, client ------------------------------------------------------------------------

def test_option_validation_and_apply():
    with pytest.raises(ValueError, match="unknown"):
        ra.validate_option({"mode": "relative", "colour": 1})
    with pytest.raises(ValueError, match="anchor"):
        ra.validate_option({"anchor": "middle"})
    with pytest.raises(ValueError, match="position"):
        ra.validate_option({"mode": "relative", "anchor": "position"})
    fe = {"windowQuant": {"window": None, "axis": {"mode": "relative", "anchor": "tss", "ruler": False}}}
    ra.apply_option(fe, ra.validate_option({"anchor": "centre", "ruler": True, "ruler_height": 24}))
    assert fe["windowQuant"]["axis"] == {"mode": "relative", "anchor": "centre", "gene": None, "position": None, "rulerHeight": 24}
    assert fe["windowQuant"]["window"] is None


def test_notebook_axis_calls_merge_and_reach_figures():
    from services.figure import notebook_settings as ns
    store = ns.record({}, {"window_quant": {"axis": {"mode": "relative", "anchor": "centre", "gene": None, "position": None, "ruler": False}}})
    store = ns.record(store, {"window_quant": {"window": {"chrom": CHROM, "from": 1, "to": 9}}})
    store = ns.record(store, {"window_quant": {"axis": {"rulerHeight": 30}}})
    assert store["window_quant"]["axis"] == {"mode": "relative", "anchor": "centre", "gene": None, "position": None, "ruler": False, "rulerHeight": 30}
    assert store["window_quant"]["window"] == {"chrom": CHROM, "from": 1, "to": 9}
    js = SimpleNamespace(notebook_settings=store)
    fe = ns.apply({}, None, js)
    assert fe["windowQuant"]["axis"] == {"mode": "relative", "anchor": "centre", "gene": None, "position": None, "ruler": False, "rulerHeight": 30}


class _Recorder:
    def __init__(self):
        self.bodies = []

    def post(self, url, json=None, timeout=None):
        self.bodies.append(json)
        return SimpleNamespace(status_code=200, headers={"content-type": "image/png"}, content=b"png", json=lambda: {})


def _client():
    from browser_client import BrowserClient
    client = BrowserClient.__new__(BrowserClient)
    client.url = "http://127.0.0.1:1"
    rec = _Recorder()
    client._http_session = lambda: rec
    client._post = lambda path, body: rec.bodies.append({"path": path, **body}) or {"ok": True}
    return client, rec


def test_client_figure_option_and_browser_engine_refusal():
    client, rec = _client()
    client.figure(session={}, metaprofile_axis={"mode": "relative", "anchor": "centre", "ruler_height": 24})
    assert rec.bodies[-1]["metaprofile_axis"] == {"mode": "relative", "anchor": "centre", "ruler_height": 24}
    client.figure(session={})
    assert "metaprofile_axis" not in rec.bodies[-1]
    with pytest.raises(ValueError, match="metaprofile_axis: headless-engine options"):
        client.figure(engine="browser", metaprofile_axis={"mode": "relative"})


def test_client_set_metaprofile_axis_ruler_switches():
    client, rec = _client()
    client.set_metaprofile_axis("relative", anchor="centre", ruler=False, ruler_height=30)
    assert rec.bodies[-1] == {"path": "/api/jupyter/settings", "window_quant": {"axis": {
        "mode": "relative", "anchor": "centre", "gene": None, "position": None, "ruler": False, "rulerHeight": 30}}}
    client.set_metaprofile_axis("relative", anchor="centre")
    assert "ruler" not in rec.bodies[-1]["window_quant"]["axis"]
    with pytest.raises(ValueError, match="ruler_height"):
        client.set_metaprofile_axis("relative", ruler_height=200)


# --- a whole figure ------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def paths(tmp_path_factory):
    return hfd.write_datasets(tmp_path_factory.mktemp("relative-axis"))


@pytest.fixture
def state():
    import server as srv
    from realpath_helpers import state_client
    with state_client(srv.app, {}) as (_client, st):
        yield st


def _render(state, session, **fields):
    from models.requests import RenderRequest
    from services.figure import api
    req = RenderRequest(session=session, load_session=True, source="session", format="svg", scale=1.0,
                        engine="headless", manifest=True, **fields)
    resp = api.render_request(req, state, None)
    reply = json.loads(resp.body)
    assert resp.status_code == 200, reply
    return base64.b64decode(reply["figure_b64"]).decode(), reply["manifest"]


def _with_metaprofile(paths):
    session = hfd.session(paths)
    for p in session["frontend"]["panels"]:
        p["subTracks"].insert(1, {"type": "composite-__default_metaprofile__", "visible": True})
    return session


def test_figure_with_the_relative_axis_grows_each_metaprofile_row(state, paths):
    svg0, m0 = _render(state, _with_metaprofile(paths))
    svg1, m1 = _render(state, _with_metaprofile(paths), metaprofile_axis={"mode": "relative", "anchor": "centre"})
    h = lambda svg: float(re.search(r'<svg [^>]*height="([\d.]+)', svg).group(1))
    panels = [p for p in m1["panels"] if any(t.startswith("composite-") for t in p["tracks"])]
    assert panels
    assert h(svg1) - h(svg0) == pytest.approx(ra.ROW_H * len(panels))
    assert ">bp from the view centre</text>" in svg1 and "bp from the" not in svg0
    # A session saved with a relative axis draws it without the option; ruler False leaves it out.
    s = _with_metaprofile(paths)
    s["frontend"]["windowQuant"] = {"axis": {"mode": "relative", "anchor": "centre"}}
    assert ">bp from the view centre</text>" in _render(state, copy.deepcopy(s))[0]
    assert "bp from the" not in _render(state, s, metaprofile_axis={"ruler": False})[0]


def test_a_chosen_gene_just_off_screen_anchors_the_band_as_in_the_browser(monkeypatch):
    """Codex 3.1.2 MED: the browser resolves a chosen gene from genes over the view padded by 1.5 views each side (its
    gene prefetch, useMetaprofileAxisBand ANCHOR_GENE_PAD); headless used only the genes in view and lost the band."""
    import services.read_auxiliary_endpoint as aux
    assert ra.anchor_gene_range(START, END) == (0, 3500)
    genes = [{"id": "NEAR", "name": "NEAR", "chrom": CHROM, "start": 2500, "end": 4000, "strand": "+"},
             {"id": "FAR", "name": "FAR", "chrom": CHROM, "start": 6000, "end": 7000, "strand": "+"}]
    seen = []
    monkeypatch.setattr(aux, "get_genes_payload", lambda state, *, chrom, start, end: (seen.append((start, end)), {"content": {"genes": genes}})[1])
    ctx, _ = _meta({"mode": "relative", "anchor": "tss", "gene": "NEAR", "position": None})
    b = ra.band(ctx)
    assert b is not None and b[0]["pos"] == 2500 and seen == [(0, 3500)]
    ctx, _ = _meta({"mode": "relative", "anchor": "tss", "gene": "FAR", "position": None})
    assert ra.band(ctx) is None
    # No chosen gene: the gene nearest the view centre among those in view, as before (none here).
    ctx, _ = _meta({"mode": "relative", "anchor": "tss", "gene": None, "position": None})
    assert ra.band(ctx) is None


def test_each_panel_keeps_its_own_orientation_in_the_figure():
    """Codex port-3.2 MED: with "Each panel navigates" and one panel reversed, the browser draws that panel (reads,
    curves, the band) reversed and the view forward; headless used the view's orientation for every panel."""
    from services.figure.spec import panel_reversed
    fe = {"navigationMode": "perPanel", "isReversed": False}
    assert panel_reversed(fe, {"reversed": True}) is True
    assert panel_reversed(fe, {}) is None
    assert panel_reversed({"navigationMode": "linked", "isReversed": False}, {"reversed": True}) is None
    assert panel_reversed({"isReversed": True}, {"liftLink": {"flip": True}}) is False
    ctx = _ctx({"navigationMode": "perPanel"})
    assert ctx.reversed is False
    ctx.panel.reversed = True
    assert ctx.reversed is True
    anchor = {"pos": 1500, "strand": "+", "name": "view centre"}
    fwd = {t["label"]: t["x"] for t in ra.ticks(START, END, False, anchor, 1000, 0)}
    rev = {t["label"]: t["x"] for t in ra.ticks(START, END, ctx.reversed, anchor, 1000, 0)}
    assert fwd["+300"] == pytest.approx(800) and rev["+300"] == pytest.approx(200)


def test_a_panel_on_its_own_reference_anchors_on_its_own_genes(monkeypatch):
    """Codex port-3.2 MED: a panel on another reference resolves its gene anchor from that reference's annotation, and
    the genes are cached per reference (same chromosome and range on two references are two lookups)."""
    import services.read_auxiliary_endpoint as aux
    import services.panel_genomes as pg
    views = {}
    monkeypatch.setattr(pg, "dataset_genome", lambda state, ds: "alt" if ds == "ds" else None)
    monkeypatch.setattr(pg, "genome_view", lambda state, key: views.setdefault(key, SimpleNamespace(key=key)))
    def payload(state, *, chrom, start, end):
        pos = 1600 if getattr(state, "key", None) == "alt" else 1300
        return {"content": {"genes": [{"id": "G", "name": "G", "chrom": chrom, "start": pos, "end": pos + 300, "strand": "+"}]}}
    monkeypatch.setattr(aux, "get_genes_payload", payload)
    ctx, _ = _meta({"mode": "relative", "anchor": "tss", "gene": None, "position": None})
    b = ra.band(ctx)
    assert b is not None and b[0]["pos"] == 1600
    monkeypatch.setattr(pg, "dataset_genome", lambda state, ds: None)
    ctx2, _ = _meta({"mode": "relative", "anchor": "tss", "gene": None, "position": None})
    assert ra.band(ctx2)[0]["pos"] == 1300
