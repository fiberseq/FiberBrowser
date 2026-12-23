"""Merge audit 63 Codex 321 r2 #7 (blocking): native Variants Compare judges Spanning reads only on each dataset's
displayed view (body ``views``), before carriers are classified and the lens samples; the measurement bound's own
``spanning`` option is a separate rule. A view wider than any read leaves nothing to compare; Spanning off, the view
judges nothing."""
import pytest

from services import variant_quant as vq
from services.signal_evidence import read_filters_for_request
from test_variants_compare import INS, _fresh_cache, _q, native  # noqa: F401 - fixtures


def _measured(out):
    return out["counts"]["carrier"] + out["counts"]["non-carrier"]


def test_compare_reads_span_the_displayed_view(native):
    base = _q(native, INS)
    assert _measured(base) > 0
    wide = {"sv": [0, 10_000_000]}
    assert _measured(_q(native, INS, views=wide)) == _measured(base)        # Spanning off: no judgement
    with read_filters_for_request(spanning=True):
        try:
            out = _q(native, INS, views=wide)
            assert _measured(out) == 0
        except vq.QuantError:
            pass                                                            # (no read left: refused, as no reads)
        # a view every carrier spans changes nothing
        a = int(INS["ref"])
        assert _measured(_q(native, INS, views={"sv": [a - 5, a + 5]})) <= _measured(base)


def test_the_view_reaches_the_native_facade_and_the_lens(monkeypatch):
    seen = {}
    monkeypatch.setattr(vq.vc if hasattr(vq, "vc") else __import__("services.variant_carriers", fromlist=["x"]),
                        "_native", lambda state, body, policy, inc: seen.setdefault("body", body) and {"reads": []})
    vq._native_statuses(object(), "sv", "chrSV", {"t": "I", "ref": 100, "len": 10}, None, (0, 200), view=(5, 150))
    assert seen["body"]["view"] == [5, 150]
    with read_filters_for_request(spanning=True):
        assert vq._view_of({"sv": [1, 2]}, "sv") == (1, 2)
    assert vq._view_of({"sv": [1, 2]}, "sv") is None


def test_a_partial_view_keeps_exactly_the_measured_reads_spanning_it(native):
    """Pinned: with Spanning on, the measured reads are exactly the base run's measured reads whose primary record
    spans the view; with it off, the same view changes nothing."""
    import pysam
    base = _q(native, INS)
    names = set(base["read_names"]["sv"].values())
    ext = {}
    for path in native.datasets["sv"].paths:
        with pysam.AlignmentFile(path) as bam:
            for r in bam.fetch("chrSV"):
                if not (r.is_secondary or r.is_supplementary) and r.query_name in names:
                    ext[r.query_name] = (r.reference_start, r.reference_end)
    a = int(INS["ref"])
    view = None
    for pad in range(500, 20_000, 250):
        spans = {n for n, (s, e) in ext.items() if s <= a - pad and e >= a + pad}
        if 0 < len(spans) < len(names):
            view = [a - pad, a + pad]
            break
    assert view is not None, "fixture reads all share one extent"
    assert set(_q(native, INS, views={"sv": view})["read_names"]["sv"].values()) == names
    with read_filters_for_request(spanning=True):
        got = set(_q(native, INS, views={"sv": view})["read_names"]["sv"].values())
    assert got == spans


def test_python_quantify_variant_sends_each_datasets_view_with_spanning_on():
    """BrowserClient parity (compareModel.ts compareViews): with Spanning on, body ``views`` per compared dataset."""
    from test_variants_compare import Recorder

    class Viewed(Recorder):
        def _variants_region(self, region):
            return ("chrSV", 9000.4, 19000.6)

        def _browser_pool(self, ds, kind):
            return (None, [])

    c = Viewed()
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"})
    assert c.calls[-1][1]["views"] == {"sv": [9000, 19001]}

    class Off(Viewed):
        def get_browser_settings(self):
            return {"spanning_only": False}
    c = Off()
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"})
    assert "views" not in c.calls[-1][1]
