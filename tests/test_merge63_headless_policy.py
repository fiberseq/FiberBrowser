"""Merge audit 63 Codex r1 #2: headless Quantify (window and hits) with no browser tab and no session reads the
request's read filters (the Python client's set_read_policy on the URL) for every setting the view did not save;
figure defaults never replace them. A saved setting still wins (compose.view_filters: "a setting the view did not
save keeps the request's"). On ft0.6.2_addnuc_fire.bam (chrT, two reads): both shown at Max gap 500 and 0, none at 200.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from test_headless_meta_locus import app  # noqa: F401

FIX = Path(__file__).resolve().parents[1] / "tests/fixtures/fibertools_frame/ft0.6.2_addnuc_fire.bam"


def _add(app, tmp_path):
    client, add, _ = app
    b = tmp_path / "g.bam"
    shutil.copy(FIX, b)
    shutil.copy(str(FIX) + ".bai", str(b) + ".bai")
    return client, add(b, "g")


def _n(reply):
    assert reply.status_code == 200, reply.text
    return sum(c["n"] for c in reply.json()["result"]["cells"])


@pytest.mark.parametrize("gap, n", [(500, 2), (200, 0), (0, 2)])
def test_window_and_hits_follow_the_request_max_gap(app, tmp_path, gap, n):
    client, _ = _add(app, tmp_path)
    url = f"/api/meta_locus/quantify?max_terminal_gap={gap}"
    assert _n(client.post(url, json={"region": "chrT:1-8000", "spec": {"measures": ["layer:nuc"]}})) == n
    hits = client.post(url, json={"region": "chrT:1-8000", "spec": {"measures": ["layer:nuc"], "bounds": "hits"},
                                  "hits": [{"chrom": "chrT", "start": 3000, "end": 3500, "id": "h"}]})
    assert _n(hits) == n


def test_a_saved_max_gap_wins_over_the_request(app, tmp_path):
    client, did = _add(app, tmp_path)
    session = {"version": "2.0", "datasets": [{"id": did, "path": str(tmp_path / "g.bam"), "label": "g"}],
               "viewport": {"chrom": "chrT", "start": 1, "end": 8000},
               "frontend": {"chrom": "chrT", "start": 1, "end": 8000, "hideTerminalGaps": True, "terminalGapThreshold": 500}}
    r = client.post("/api/meta_locus/quantify?max_terminal_gap=200", json={"session": session, "spec": {"measures": ["layer:nuc"]}})
    assert _n(r) == 2


def test_unsaved_read_filters_take_the_request(monkeypatch):
    from services import signal_evidence as se
    from services.figure.spec import _request_read_filters
    fe = {"minFootprints": 5, "showDuplicateReads": False, "spanningOnly": False, "minFpQuality": 0,
          "hideTerminalGaps": True, "terminalGapThreshold": 500}
    tokens = [(se._hide_uncalled, se._hide_uncalled.set(False)), (se._spanning, se._spanning.set(True)),
              (se._include_duplicates, se._include_duplicates.set(True)), (se._min_fp_quality, se._min_fp_quality.set(80)),
              (se._max_terminal_gap, se._max_terminal_gap.set(0))]
    try:
        out = dict(fe)
        _request_read_filters(out, set())
        assert out == {"minFootprints": -1, "showDuplicateReads": True, "spanningOnly": True, "minFpQuality": 80,
                       "hideTerminalGaps": False, "terminalGapThreshold": 500}
        kept = dict(fe)
        _request_read_filters(kept, set(fe))          # every one saved: the view's
        assert kept == fe
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)
    outside = dict(fe)
    _request_read_filters(outside, set())             # outside a request: the defaults stand
    assert outside == fe


def test_notebook_settings_equal_to_the_defaults_still_win_over_the_request():
    """Codex r2 #11: set_read_filters(show_duplicates=False, min_footprints=5) with no tab keeps those values even when
    the request's policy says duplicates and All reads; apply reports what it assigned, a default value included."""
    from types import SimpleNamespace

    from services import signal_evidence as se
    from services.figure.notebook_settings import apply
    from services.figure.spec import _request_read_filters
    fe = {"minFootprints": 5, "showDuplicateReads": False, "spanningOnly": False, "minFpQuality": 0,
          "hideTerminalGaps": True, "terminalGapThreshold": 500}
    js = SimpleNamespace(notebook_settings={"min_footprints": 5, "show_duplicate_reads": False})
    assigned: set = set()
    apply(fe, None, jupyter_state=js, assigned=assigned)
    assert {"minFootprints", "showDuplicateReads"} <= assigned
    tokens = [(se._hide_uncalled, se._hide_uncalled.set(False)), (se._include_duplicates, se._include_duplicates.set(True))]
    try:
        _request_read_filters(fe, assigned)
        assert fe["minFootprints"] == 5 and fe["showDuplicateReads"] is False
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)
