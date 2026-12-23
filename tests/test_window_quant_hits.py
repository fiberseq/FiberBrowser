"""Quantify over selected hits (HUB_32 P6) on the server and through BrowserClient.quantify(spec, hits=...): one hit is
exactly that window, three hits are read-hit units, a hit outside the view reads a fresh sample per hit, a session's
selection is the default hit list, a meta-locus refuses, and quantify(...).figure() is a tested refusal."""
from __future__ import annotations

import pytest

from test_headless_meta_locus import DEMO, app  # noqa: F401

body_rows = lambda tsv: [line for line in tsv.split("\n") if line and not line.startswith("#")]  # noqa: E731


def demo_span():
    import pysam
    with pysam.AlignmentFile(str(DEMO)) as f:
        spans = [(r.reference_start, r.reference_end) for r in f.fetch("chr19")]
    return min(a for a, _ in spans), max(b for _, b in spans)


def genomic_session(did, start, end, **fe):
    return {"version": "2.0", "datasets": [{"id": did, "path": str(DEMO), "label": "demo"}],
            "viewport": {"chrom": "chr19", "start": start, "end": end},
            "frontend": {"chrom": "chr19", "start": start, "end": end, **fe}}


@pytest.fixture
def view(app):
    client, add, _tmp = app
    did = add(DEMO, "demo")
    lo, hi = demo_span()
    mid = (lo + hi) // 2
    start, end = mid - 2000, mid + 2000
    hits = [{"chrom": "chr19", "start": mid - 300, "end": mid - 100, "id": "h1", "label": "Hit 1"},
            {"chrom": "chr19", "start": mid + 200, "end": mid + 260, "id": "h2", "label": "Hit 2"},
            {"chrom": "chr19", "start": mid - 150, "end": mid + 50, "id": "h3", "label": "Hit 3"}]
    return client, did, genomic_session(did, start, end), hits


SPEC = {"measures": ["layer:nuc", "layer:tf"], "comparison": "datasets", "resamples": 200}


def test_one_hit_is_exactly_that_window(view):
    client, _did, session, hits = view
    h = hits[0]
    win = client.post("/api/meta_locus/quantify", json={"session": session, "window_genomic": [h["start"], h["end"]], "spec": SPEC}).json()
    one = client.post("/api/meta_locus/quantify", json={"session": session, "hits": [h], "spec": SPEC}).json()
    assert win.get("success") and one.get("success"), (win, one)
    assert body_rows(one["tsv"]) == body_rows(win["tsv"])
    assert one["result"]["cells"] == win["result"]["cells"]
    assert one["hits"]["hits"] == [{"id": "h1", "label": "Hit 1", "chrom": "chr19", "from": h["start"], "to": h["end"]}]
    assert one["hits_in_view"] is True and "1 selected hit" in one["header"][0]


def test_three_hits_are_read_hit_units_and_union_counts_each_read_once(view):
    client, _did, session, hits = view
    singles = [client.post("/api/meta_locus/quantify", json={"session": session, "hits": [h], "spec": SPEC}).json() for h in hits]
    three = client.post("/api/meta_locus/quantify", json={"session": session, "hits": hits, "spec": SPEC}).json()
    union = client.post("/api/meta_locus/quantify", json={"session": session, "hits": hits, "spec": {**SPEC, "hit_union": True}}).json()
    assert three["success"] and union["success"]
    n = lambda r, m: next(c["n"] for c in r["result"]["cells"] if c["measure"] == m)  # noqa: E731
    # Each read-hit pair one unit: n is the sum over the hits; union: each read once (fewer: hits 1 and 3 overlap).
    assert n(three, "layer:nuc") == sum(n(s, "layer:nuc") for s in singles)
    assert n(union, "layer:nuc") < n(three, "layer:nuc")
    assert len(three["result"]["hits"]) == 3 and three["result"]["boundsBp"] == pytest.approx((200 + 60 + 200) / 3)
    assert "each read-hit pair one unit" in three["header"][0] and "each read once" in union["header"][0]


def test_a_hit_outside_the_view_reads_a_fresh_sample_per_hit(view):
    client, did, session, hits = view
    narrow = genomic_session(did, hits[0]["start"] - 50, hits[0]["end"] + 50)
    out = client.post("/api/meta_locus/quantify", json={"session": narrow, "hits": hits, "spec": SPEC}).json()
    assert out["success"], out
    assert out["hits_in_view"] is False and out["read_source"] == "fetch"
    assert "a fresh sample per hit" in out["header"][0]
    assert all(m["units"] == "exact" for m in out["result"]["measures"])


def test_hits_outside_the_view_read_with_the_views_read_filters(view):
    """3.2 hits read their own loci with the view's read filters (3.1.3), as the in-view path does: a higher
    Min footprints leaves out under-called reads at every hit."""
    client, did, _session, hits = view
    n = lambda r: next(c["n"] for c in r["result"]["cells"] if c["measure"] == "layer:nuc")  # noqa: E731
    got = {}
    for mf in (0, 20):
        narrow = genomic_session(did, hits[0]["start"] - 50, hits[0]["end"] + 50, minFootprints=mf)
        out = client.post("/api/meta_locus/quantify", json={"session": narrow, "hits": hits, "spec": SPEC}).json()
        assert out["success"] and out["hits_in_view"] is False, out
        assert out["read_filters"]["min_footprints"] == mf
        got[mf] = n(out)
    assert 0 < got[20] < got[0]


def test_the_sessions_selection_is_the_default_hit_list(view):
    client, did, session, hits = view
    refs = [{"kind": "fp-class", "source": "run", "id": h["id"], "chrom": h["chrom"], "start": h["start"], "end": h["end"], "label": h["label"]} for h in hits]
    sel = genomic_session(did, session["viewport"]["start"], session["viewport"]["end"], selectedFeatures=refs)
    out = client.post("/api/meta_locus/quantify", json={"session": sel, "spec": {**SPEC, "bounds": "hits"}}).json()
    given = client.post("/api/meta_locus/quantify", json={"session": session, "hits": hits, "spec": SPEC}).json()
    assert out["success"], out
    assert body_rows(out["tsv"]) == body_rows(given["tsv"])
    none = client.post("/api/meta_locus/quantify", json={"session": session, "spec": {**SPEC, "bounds": "hits"}})
    assert none.status_code == 400 and "no hit with a span" in none.json()["error"]


def test_a_saved_hub_hit_is_in_the_default_hit_list(view):
    """A 3.2 export keeps hub-only hits (scan hits, peaks, geometries) in featureHub.selectedFeatures and leaves them
    out of the top-level list (3.0.x readers); a 3.1.0 file has only featureHub.selected. Both replay all the hits."""
    client, did, session, hits = view
    vp = session["viewport"]
    entry = lambda h, i: {"setId": "hub:abc:fp", "hitId": h["id"], "typeId": "fp.tfsite", "chrom": h["chrom"], "start": h["start"],  # noqa: E731
                          "end": h["end"], "anchor": (h["start"] + h["end"]) // 2, "label": h["label"], "hasStates": True}
    hub_refs = [{"hubHit": entry(h, i), "kind": "fp-tfsite", "source": "hub:abc:fp", "id": h["id"], "chrom": h["chrom"],
                 "start": h["start"], "end": h["end"], "label": h["label"]} for i, h in enumerate(hits)]
    given = client.post("/api/meta_locus/quantify", json={"session": session, "hits": hits, "spec": SPEC}).json()
    native = genomic_session(did, vp["start"], vp["end"], selectedFeatures=[],
                             featureHub={"selected": [r["hubHit"] for r in hub_refs], "selectedFeatures": hub_refs})
    old = genomic_session(did, vp["start"], vp["end"], selectedFeatures=[], featureHub={"selected": [r["hubHit"] for r in hub_refs]})
    for sess in (native, old):
        out = client.post("/api/meta_locus/quantify", json={"session": sess, "spec": {**SPEC, "bounds": "hits"}}).json()
        assert out.get("success"), out
        assert [(h["chrom"], h["from"], h["to"]) for h in out["hits"]["hits"]] == [(h["chrom"], h["start"], h["end"]) for h in hits]
        assert out["result"]["cells"] == given["result"]["cells"]


def test_union_over_overlapping_hits_is_their_merged_window(view):
    """hit_union counts a base once: hits 1 and 3 overlap, so union over them is the window spanning both."""
    client, _did, session, hits = view
    h1, h3 = hits[0], hits[2]
    assert h1["end"] > h3["start"]
    union = client.post("/api/meta_locus/quantify", json={"session": session, "hits": [h1, h3], "spec": {**SPEC, "hit_union": True}}).json()
    win = client.post("/api/meta_locus/quantify", json={"session": session, "window_genomic": [h1["start"], h3["end"]], "spec": SPEC}).json()
    assert union["success"] and win["success"]
    assert union["result"]["cells"] == win["result"]["cells"]


def _with_windows(session, windows, spec):
    s = {**session, "frontend": {**session["frontend"], "windowQuant": {
        "version": 2, "window": {k: windows[0][k] for k in ("chrom", "from", "to")}, "windows": windows,
        "activeWindowId": windows[0]["id"], "spec": spec}}}
    return s


def _win(i, a, b, stat="mean", measures=(), color="#2563eb"):
    return {"id": i, "name": f"Window {i}", "chrom": "chr19", "from": a, "to": b, "stat": stat, "measures": list(measures), "color": color}


def test_a_single_saved_max_window_replays_as_the_browser_does(view):
    """One saved window with stat max: the browser computes it per window (its statistic), not the plain mean."""
    client, _did, session, _hits = view
    vp = session["viewport"]
    a, b = vp["start"] + 1500, vp["start"] + 2500
    out = client.post("/api/meta_locus/quantify", json={"session": _with_windows(session, [_win("w1", a, b, "max")], SPEC)}).json()
    own = client.post("/api/meta_locus/quantify", json={"session": session, "spec": SPEC, "windows": [
        {"id": "w1", "name": "Window w1", "window_genomic": [a, b], "stat": "max", "color": "#2563eb"}]}).json()
    assert out.get("success") and own.get("success"), (out, own)
    assert [w["stat"] for w in out.get("windows", [])] == ["max"]
    assert out["result"]["cells"] == own["result"]["cells"]


def test_a_single_saved_window_with_assigned_measures_quantifies_only_those(view):
    client, _did, session, _hits = view
    vp = session["viewport"]
    a, b = vp["start"] + 1500, vp["start"] + 2500
    out = client.post("/api/meta_locus/quantify", json={"session": _with_windows(session, [_win("w1", a, b, measures=["layer:tf"])], SPEC)}).json()
    own = client.post("/api/meta_locus/quantify", json={"session": session, "spec": SPEC, "windows": [
        {"id": "w1", "name": "Window w1", "window_genomic": [a, b], "measures": ["layer:tf"], "color": "#2563eb"}]}).json()
    assert out.get("success") and own.get("success"), (out, own)
    assert len(out.get("windows", [])) == 1
    assert {c["measure"] for c in out["result"]["cells"]} == {"w1::layer:tf"}
    assert out["result"]["cells"] == own["result"]["cells"]


def test_bounds_region_ignores_saved_windows_as_the_browser_does(view):
    client, _did, session, _hits = view
    vp = session["viewport"]
    wins = [_win("w1", vp["start"] + 100, vp["start"] + 600, "max"), _win("w2", vp["start"] + 1500, vp["start"] + 2500, color="#b45309")]
    spec = {**SPEC, "bounds": "region"}
    out = client.post("/api/meta_locus/quantify", json={"session": _with_windows(session, wins, spec)}).json()
    plain = client.post("/api/meta_locus/quantify", json={"session": session, "spec": spec}).json()
    assert out.get("success") and plain.get("success"), (out, plain)
    assert "windows" not in out and out["bounds"]["kind"] == "region"
    assert out["result"]["cells"] == plain["result"]["cells"]


def test_hits_refuse_on_a_meta_locus_and_with_windows(app, tmp_path):
    client, add, tmp = app
    add(DEMO, "demo")
    from test_headless_meta_locus import bed_file
    spec = {"bed": str(bed_file(tmp)), "anchor": "start", "flank_bp": 1500, "seed": 2, "count": 100}
    r = client.post("/api/meta_locus/quantify", json={"meta_locus": spec, "hits": [{"chrom": "chr19", "start": 1, "end": 50}],
                                                      "spec": {"measures": ["layer:nuc"]}})
    assert r.status_code == 400 and "meta-locus sites" in r.json()["error"]
    r = client.post("/api/meta_locus/quantify", json={"meta_locus": spec, "hits": [{"chrom": "chr19", "start": 1, "end": 50}],
                                                      "windows": [{"window": [-10, 10]}], "spec": {"measures": ["layer:nuc"]}})
    assert r.status_code == 400 and "windows or hits" in r.json()["error"]


def test_browser_client_quantify_with_three_hits_is_the_servers_table(view, monkeypatch):
    """quantify(spec, hits=[3]) (P7a refused it): the request it sends, its table equal to the endpoint's, and the
    reply's figure() refusal."""
    client, _did, session, hits = view
    from browser_client import BrowserClient, QuantifyResult
    c = BrowserClient.__new__(BrowserClient)
    sent = []

    def post(path, body, timeout=1800):
        sent.append((path, body))
        r = client.post(path, json=body)
        assert r.status_code == 200, r.text
        return r.json()
    monkeypatch.setattr(c, "_post_json_or_raise", post, raising=False)
    monkeypatch.setattr(c, "_meta_numbers_body", lambda meta, sess, seed, count, load: {"session": session}, raising=False)
    rows = [{"hit": {"chrom": h["chrom"], "start": h["start"], "end": h["end"], "hit_id": h["id"], "label": h["label"]}} for h in hits]
    out = c.quantify(SPEC, hits=rows)
    path, body = sent[-1]
    assert path == "/api/meta_locus/quantify" and [h["id"] for h in body["hits"]] == ["h1", "h2", "h3"]
    direct = client.post("/api/meta_locus/quantify", json={"session": session, "hits": hits, "spec": SPEC}).json()
    assert isinstance(out, QuantifyResult) and body_rows(out["tsv"]) == body_rows(direct["tsv"])
    assert len(out["result"]["hits"]) == 3
    with pytest.raises(NotImplementedError, match="drawn by the browser"):
        out.figure()
    with pytest.raises(ValueError, match="windows or hits"):
        c.quantify(SPEC, hits=rows, windows=[{"window": [-10, 10]}])


def _with_relative_window(session, spec):
    """A session whose active Quantify window is gene-relative (saved on an ordinary genomic view)."""
    return {**session, "frontend": {**session["frontend"], "windowQuant": {
        "version": 2, "window": {"chrom": "", "from": -200, "to": 50, "relative": True}, "spec": spec}}}


@pytest.mark.parametrize("bounds", ["region", "hits"])
def test_region_and_hits_bypass_a_saved_relative_window(view, bounds):
    """effectiveBounds: only bounds 'window' reads the saved window; region and hits never resolve it (the browser
    quantifies them whatever the active window is), so a relative window there is no reason to refuse."""
    client, did, session, hits = view
    vp = session["viewport"]
    refs = [{"kind": "fp-class", "source": "run", "id": h["id"], "chrom": h["chrom"], "start": h["start"], "end": h["end"],
             "label": h["label"]} for h in hits]
    base = genomic_session(did, vp["start"], vp["end"], selectedFeatures=refs) if bounds == "hits" else session
    spec = {**SPEC, "bounds": bounds}
    out = client.post("/api/meta_locus/quantify", json={"session": _with_relative_window(base, spec)}).json()
    plain = client.post("/api/meta_locus/quantify", json={"session": base, "spec": spec}).json()
    assert out.get("success") and plain.get("success"), (out, plain)
    assert out["bounds"]["kind"] == bounds
    assert out["result"]["cells"] == plain["result"]["cells"]
    # Bounds 'window' still says why a relative window cannot resolve here.
    r = client.post("/api/meta_locus/quantify", json={"session": _with_relative_window(session, {**SPEC, "bounds": "window"})})
    assert r.status_code == 400 and "relative to a gene anchor" in r.json()["error"]


def test_a_saved_window_on_another_chromosome_is_left_out(view):
    """A named window keeps its chromosome: saved on chr1 and replayed on a chr19 view with overlapping numbers, it
    does not resolve here (windowGenomic), so the browser leaves it out; the headless replay does the same."""
    client, _did, session, _hits = view
    vp = session["viewport"]
    a, b = vp["start"] + 1500, vp["start"] + 2500
    other = {**_win("w1", a, b, "max"), "chrom": "chr1"}
    out = client.post("/api/meta_locus/quantify", json={"session": _with_windows(session, [other], SPEC)}).json()
    plain = client.post("/api/meta_locus/quantify", json={"session": session, "spec": SPEC}).json()
    assert out.get("success") and plain.get("success"), (out, plain)
    assert "windows" not in out
    assert out["result"]["cells"] == plain["result"]["cells"]
    # One on this chromosome and one off it: only this chromosome's window is quantified.
    here = _win("w2", a, b, "max", color="#b45309")
    both = client.post("/api/meta_locus/quantify", json={"session": _with_windows(session, [other, here], SPEC)}).json()
    assert both.get("success"), both
    assert [w["id"] for w in both["windows"]] == ["w2"]
    assert {c["measure"].split("::")[0] for c in both["result"]["cells"]} == {"w2"}
