"""Merge audit 63 Codex 321 r3 #9: a QC-fail read shown by choice is exempt from the call rules, never from Spanning:
one of its rows must span the view."""
from test_merge63_variants_hide_span_32 import _layers


def test_a_shown_qcfail_read_must_still_span_the_view(monkeypatch):
    from services.signal_evidence import read_filters_for_request
    fvl, ds = _layers(monkeypatch)
    monkeypatch.setattr(fvl, "has_layer", lambda d, layer: True)
    monkeypatch.setattr(fvl, "qcfail_read_ids", lambda d, chrom: frozenset({"r", "w"}))
    body = {"min_footprints": 0, "include_qcfail": True}
    assert fvl._visible(ds, "chrT", 0, 100, body, view=True)("r")                 # Spanning off: shown by choice
    with read_filters_for_request(spanning=True):
        v = fvl._visible(ds, "chrT", 0, 100, body, view=True)
        assert (v("r"), v("w")) == (False, True)                                  # r: no row spans [0, 100)
        v5 = fvl._visible(ds, "chrT", 0, 100, dict(body, min_footprints=5), view=True)
        assert (v5("r"), v5("w")) == (False, True)                                # (exempt from the threshold)
    assert not fvl._visible(ds, "chrT", 0, 100, {"min_footprints": 0}, view=True)("w")   # not shown: hidden
