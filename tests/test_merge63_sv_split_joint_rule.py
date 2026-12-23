"""Merge audit 63 Codex 321 r2 #2 (blocking): a bigBed SV split judges Min footprints and Spanning on the same row,
as the read track does. Read "x" has a non-spanning row with three footprints and a spanning row with two: at Min
footprints 3 with Spanning [0, 100) the read track hides it; the split must leave it out too."""
import types

import services.fiberhmm_variant_layers as fvl
from services.signal_evidence import min_footprints_for_request

ROWS = [(0, 60, "x\t0\t+\t0\t60\t0\t3\t5,5,5\t0,20,40"), (0, 100, "x\t0\t+\t0\t100\t0\t2\t5,5\t0,30"),
        (0, 100, "w\t0\t+\t0\t100\t0\t3\t5,5,5\t0,30,60")]


def _patch(monkeypatch):
    monkeypatch.setattr(fvl, "_entries", lambda path, chrom, a, b: (chrom, ROWS))
    monkeypatch.setattr(fvl, "_footprint_paths", lambda ds: ["fp.bb"])
    monkeypatch.setattr(fvl, "_extent_paths", lambda ds, layers: ["fp.bb"])
    monkeypatch.setattr(fvl, "_call_layer_paths", lambda ds: [])
    monkeypatch.setattr(fvl, "_lift_of", lambda ds: None)
    monkeypatch.setattr(fvl, "gap_rejected_read_ids", lambda *a, **k: frozenset())
    return types.SimpleNamespace(id="d", companion_layers={}, layer_type="footprint", paths=[])


def test_split_visibility_judges_both_rules_on_one_row(monkeypatch):
    ds = _patch(monkeypatch)
    with min_footprints_for_request(3):
        shown = fvl._visible(ds, "chrT", 0, 100, {}, spans=(0, 100))
        assert (shown("x"), shown("w")) == (False, True)
        assert fvl._visible(ds, "chrT", 0, 100, {})("x") is True      # (no Spanning: its 3-footprint row shows it)


def test_the_split_asks_for_the_joint_rule(monkeypatch):
    seen = {}
    monkeypatch.setattr(fvl, "_visible", lambda *a, **k: seen.update(k) or (lambda _n: False))
    monkeypatch.setattr(fvl, "dataset_rows", lambda *a, **k: [])
    monkeypatch.setattr(fvl, "_reference_extents", lambda *a, **k: {})
    fvl.sv_split_payload(types.SimpleNamespace(), object(), chrom="chrT", start=0, end=100, t="D", ref=40, length=20,
                         spanning=(0, 100))
    assert seen.get("spans") == (0, 100)
