"""Headless Quantify reads the reads the read track shows (3.1.2): Min footprints (default 5, -1 for "All reads,
including uncalled") and the view's other read filters go with every fresh read request, and the answer says its
read basis in one line, as the browser's card does (features/windowQuant/readBasis.ts)."""
from __future__ import annotations

import pytest

from test_headless_meta_locus import DEMO, app, bed_file  # noqa: F401


def test_read_filters_default_to_the_browsers_and_follow_the_view():
    from services.meta_locus_numbers import read_basis_text, read_filters
    f = read_filters({})
    assert (f["min_footprints"], f["hide_uncalled"], f["_min_footprints"]) == (5, True, 5)
    f = read_filters({"minFootprints": -1, "spanningOnly": True, "showDuplicateReads": True, "minFpQuality": 30})
    assert (f["min_footprints"], f["hide_uncalled"], f["spanning"], f["include_duplicates"], f["min_fp_quality"]) == (0, False, True, True, 30)
    assert read_basis_text({"a": {"used": 4000}, "b": {"used": 560}}, read_filters({})) == "4,560 reads (Min footprints 5)"
    assert read_basis_text({"a": {"used": 1}}, read_filters({"minFootprints": 0})) == "1 read (Min footprints off)"


def test_fresh_reads_send_the_read_filters(monkeypatch):
    import services.read_endpoint as re_
    from services import meta_locus_numbers as mln
    seen = []
    monkeypatch.setattr(re_, "compact_reads_payload_for_request", lambda st, **kw: seen.append(kw) or {"reads": []})
    view = {"chrom": "chr1", "start": 0, "end": 100}
    mln._fresh_reads(object(), view, ["d"], ["nuc"], False, 10, 1, mln.read_filters({}))
    assert seen[-1]["min_footprints"] == 5 and seen[-1]["hide_uncalled"] is True
    mln._fresh_reads(object(), view, ["d"], ["nuc"], False, 10, 1, mln.read_filters({"minFootprints": -1}))
    assert seen[-1]["min_footprints"] == 0 and seen[-1]["hide_uncalled"] is False


@pytest.mark.parametrize("mf", [None, 0, 22])
def test_quantify_follows_min_footprints_and_says_its_read_basis(app, mf):  # noqa: F811
    client, add, tmp = app
    add(DEMO, "demo")
    spec = {"bed": str(bed_file(tmp)), "anchor": "start", "flank_bp": 1500, "seed": 2, "count": 200}
    body = {"meta_locus": spec, "spec": {"measures": ["layer:nuc"], "readSource": "fetch"}}
    if mf is not None:
        body["min_footprints"] = mf
    out = client.post("/api/meta_locus/quantify", json=body).json()
    want = 5 if mf is None else mf
    assert out["read_filters"]["min_footprints"] == want
    label = f"Min footprints {want}" if want else "Min footprints off"
    assert out["read_basis"].endswith(f"({label})")
    assert any(line.startswith("read basis: ") and label in line for line in out["header"])


def test_a_higher_min_footprints_leaves_out_under_called_reads(app):  # noqa: F811
    client, add, tmp = app
    add(DEMO, "demo")
    spec = {"bed": str(bed_file(tmp)), "anchor": "start", "flank_bp": 1500, "seed": 2, "count": 200}
    used = {}
    for mf in (0, 20):
        out = client.post("/api/meta_locus/quantify", json={"meta_locus": spec, "min_footprints": mf,
                                                           "spec": {"measures": ["layer:nuc"], "readSource": "fetch"}}).json()
        used[mf] = sum(s["used"] for s in out["sampled"].values())
    assert 0 < used[20] < used[0]


def test_the_python_twin_sends_min_footprints(monkeypatch):
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    sent = {}
    monkeypatch.setattr(c, "_meta_numbers_body", lambda *a: {}, raising=False)
    monkeypatch.setattr(c, "_post_json_or_raise", lambda path, body: sent.update(path=path, body=body) or {"tsv": ""}, raising=False)
    c.quantify_window(bounds={"window": [0, 10]}, min_footprints=-1)
    assert sent["path"] == "/api/meta_locus/quantify" and sent["body"]["min_footprints"] == -1
    c.quantify_window(bounds={"window": [0, 10]})
    assert "min_footprints" not in sent["body"]  # the session's setting, else 5 (the server's default)


def test_fresh_reads_leave_out_reads_hidden_in_the_datasets_panels(monkeypatch):
    """Hide read: a fresh sample (the view's, and each hit's outside the view, 3.2) leaves out the reads no panel of the
    dataset shows, as the browser's compactReads does (sources.ts hiddenInEveryPanel; audit 63 B-H9: a read hidden in
    one panel but shown in another stays)."""
    import services.read_endpoint as re_
    from services import meta_locus_numbers as mln
    monkeypatch.setattr(re_, "compact_reads_payload_for_request",
                        lambda st, **kw: {"reads": [{"id": "r1"}, {"id": "r2", "analysis_id": "r2_1"}, {"id": "r3"}]})
    view = {"chrom": "chr1", "start": 0, "end": 100}
    fe = {"excludedReadIds": {"pA": ["r1", "r2_1"], "other": ["r3"]}}
    hidden = mln._panel_hidden(fe, [{"key": "pA", "datasetId": "d"}], ("chr1", 0, 100))
    got = mln._fresh_reads(object(), view, ["d"], ["nuc"], False, 10, 1, mln.read_filters(fe), hidden)
    assert [r["id"] for r in got[0][1]] == ["r3"]
    # Two panels of the dataset: a read hidden in one and shown in the other is still a read the view shows.
    fe = {"excludedReadIds": {"pA": ["r1", "r2_1"], "pB": ["r1"]}}
    hidden = mln._panel_hidden(fe, [{"key": "pA", "datasetId": "d"}, {"key": "pB", "datasetId": "d"}], ("chr1", 0, 100))
    got = mln._fresh_reads(object(), view, ["d"], ["nuc"], False, 10, 1, mln.read_filters(fe), hidden)
    assert [r["id"] for r in got[0][1]] == ["r2", "r3"]
