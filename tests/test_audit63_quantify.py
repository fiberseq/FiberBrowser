"""Audit 63 (FB 3.2) Quantify fixes: C-3 quantify(min_footprints=) reaches the server, C-2 explicit named windows
measure their own spans over a session's saved bounds "hits", C-29 named-window replies carry read provenance."""
from __future__ import annotations

import pytest

from test_headless_meta_locus import DEMO, app  # noqa: F401
from test_window_quant_hits import SPEC, genomic_session, view  # noqa: F401


def _client(sent):
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.url = "http://x"
    c._post_json_or_raise = lambda path, body, timeout=1800: sent.append((path, body)) or {"tsv": "", "result": {}}
    c._meta_numbers_body = lambda meta, sess, seed, count, load: {"session": {}}
    return c


@pytest.mark.parametrize("call", [
    lambda c: c.quantify(min_footprints=-1),
    lambda c: c.quantify({"min_footprints": -1}),
    lambda c: c.quantify(minFootprints=-1),
    lambda c: c.quantify_window(min_footprints=-1),
    lambda c: c.quantify_window(spec={"minFootprints": -1}),
])
def test_c3_quantify_min_footprints_reaches_the_request(call):
    sent = []
    call(_client(sent))
    path, body = sent[-1]
    assert path == "/api/meta_locus/quantify" and body["min_footprints"] == -1
    assert "min_footprints" not in body["spec"] and "minFootprints" not in body["spec"]


def test_c3_two_different_min_footprints_are_refused():
    with pytest.raises(ValueError, match="differ"):
        _client([]).quantify({"min_footprints": 0}, min_footprints=5)
    with pytest.raises(ValueError, match="differ"):
        _client([]).quantify({"minFootprints": 3}, minFootprints=0)
    with pytest.raises(ValueError, match="differ"):
        _client([]).quantify_window(spec={"minFootprints": 3}, minFootprints=0)


def test_c3_supplied_selection_states_refuse_min_footprints():
    with pytest.raises(ValueError, match="states or min_footprints"):
        _client([]).quantify(comparison="selection", classes=[{"kind": "fp-class", "source": "s", "id": "a"}],
                             states={"features": [], "by_dataset": {}}, min_footprints=0)


def test_c3_selection_quantify_sends_min_footprints_with_the_states_request(monkeypatch):
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.url = "http://x"
    seen = []
    monkeypatch.setattr(c, "get_feature_states", lambda refs, params=None: seen.append(params) or {"features": [], "by_dataset": {}}, raising=False)
    monkeypatch.setattr(c, "get_feature_selection", lambda: {"classes": [{"kind": "fp-class", "source": "s", "id": "a"}],
                                                            "states_query": {"hide_uncalled": "false"}}, raising=False)
    monkeypatch.setattr(c, "_hub_refs", lambda classes: list(classes), raising=False)
    monkeypatch.setattr(c, "get_datasets", lambda: [{"id": "d"}], raising=False)
    import services.window_quant_selection as ws
    monkeypatch.setattr(ws, "quantify_selection", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop")))
    c.set_read_policy(hide_uncalled=False)   # the client's policy never overrides the call's Min footprints
    for mf, hide in ((7, "true"), (0, "true"), (-1, "false")):
        with pytest.raises(RuntimeError, match="stop"):
            c.quantify(comparison="selection", min_footprints=mf)
        assert seen[-1]["min_footprints"] == mf and seen[-1].get("hide_uncalled") == hide


def test_c3_server_honours_min_footprints_inside_the_spec(view):  # noqa: F811
    client, _did, session, _hits = view
    out = client.post("/api/meta_locus/quantify", json={"session": session, "spec": {**SPEC, "min_footprints": 0}}).json()
    assert out["success"] and out["read_filters"]["min_footprints"] == 0, out


def test_c2_explicit_windows_override_saved_hit_bounds(view):  # noqa: F811
    client, did, session, hits = view
    vp = session["viewport"]
    refs = [{"kind": "fp-class", "source": "run", "id": h["id"], "chrom": h["chrom"], "start": h["start"], "end": h["end"]} for h in hits[:1]]
    sel = genomic_session(did, vp["start"], vp["end"], selectedFeatures=refs,
                          windowQuant={"version": 2, "spec": {**SPEC, "bounds": "hits"}})
    a, b = hits[1]["start"], hits[1]["end"]
    wins = [{"name": "A", "window_genomic": [a, b]}, {"name": "B", "window_genomic": [vp["start"] + 100, vp["start"] + 400]}]
    out = client.post("/api/meta_locus/quantify", json={"session": sel, "windows": wins, "spec": SPEC}).json()
    assert out["success"], out
    assert [(w["from"], w["to"]) for w in out["windows"]] == [(a, b), (vp["start"] + 100, vp["start"] + 400)]
    one = client.post("/api/meta_locus/quantify", json={"session": session, "window_genomic": [a, b], "spec": SPEC}).json()
    hit = client.post("/api/meta_locus/quantify", json={"session": session, "hits": hits[:1], "spec": SPEC}).json()
    pick = lambda r, m: [(c["group"], c["n"], c.get("value")) for c in r["result"]["cells"] if c["measure"] == m]  # noqa: E731
    # Window A measured its own span (the single-window table over A), not the session's selected hit.
    assert pick(out, "w1::layer:nuc") == pick(one, "layer:nuc")
    assert pick(one, "layer:nuc") != pick(hit, "layer:nuc")
    assert "hits" not in out


def test_c29_named_windows_carry_read_basis_and_filters(view):  # noqa: F811
    client, _did, session, hits = view
    vp = session["viewport"]
    wins = [{"name": "A", "window_genomic": [vp["start"] + 100, vp["start"] + 300]},
            {"name": "B", "window_genomic": [vp["start"] + 500, vp["start"] + 900]}]
    out = client.post("/api/meta_locus/quantify", json={"session": session, "windows": wins, "spec": SPEC, "min_footprints": 0}).json()
    assert out["success"], out
    assert out["read_filters"]["min_footprints"] == 0 and out["read_basis"].endswith("(Min footprints off)")
