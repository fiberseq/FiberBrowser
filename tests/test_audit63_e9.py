"""Audit 63 e9 (FB 3.2 State rules, whole calls after the e8 redesign): every step that rebuilds a read's calls keeps
each call paired with its own whole span (``source_intervals``).

- FIRE MSPs (as/al) take their own whole span, never a primary gap's whose clipped coordinates match (H1).
- A circular record's parts keep their primary calls' spans when joined across the origin (H2).
- The nucleosome quality filter (nq) drops a footprint's span with it (M1).
- A lifted dataset's cut calls (MA layers and ns/nl footprints) are evaluated cut and counted, never given a span
  the lift did not map (H4; e9 round: lifted whole spans are not carried).
"""
from __future__ import annotations

import os
from array import array

import pytest

from services import state_rules as sr
from services import state_rules_runtime as rt

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "fire_simple")


def _table(state, rules, anchor, ds, **kw):
    out = rt.label(state, rules=rules, anchors=[anchor], dataset_ids=[ds], layers=False, **kw)
    return [(r["k"], r["n"]) for r in out["table"]], out.get("clipped")


@pytest.mark.parametrize("prefetch", [1, 20])
def test_e9_fire_msps_keep_their_own_whole_span(prefetch):
    from state.browser_state import BrowserState
    st = BrowserState(None, None, None, None)
    st.config["prefetch_multiplier"] = prefetch
    ds = st.add_dataset("f", os.path.join(FIXTURES, "apply_then_ft062_fire.bam"), label="f").id
    anchor = {"id": "a1", "kind": "site", "chrom": "chrT", "pos": 930, "strand": ".", "label": "a1"}
    rules = sr.normalize_rule_set({"states": [{"id": "m", "label": "M", "targetLayers": ["msp"], "sizeMin": 300,
                                               "window": {"from": -20, "to": 20}}]})
    for region in ({}, {"start": 900, "end": 960}):
        inp = rt.build_input(st, rules=rules, anchors=[anchor], dataset_ids=[ds], max_reads=-1, **region)
        assert not inp.get("clipped")
        assert {r["id"]: sorted(map(tuple, r["calls"]["msp"])) for r in inp["reads"]} == {
            "read_fwd": [(817, 1186)], "read_rev": [(804, 1202)]}
        assert _table(st, rules, anchor, ds, **region) == ([(2, 2)], {})


def _circular_state(tmp_path, ns=(50, 100, 300, 600, 700, 850), nl=(30, 150, 40, 40, 150, 40), *, start=1500, length=1000, ma=None):
    """A 2 kb circular contig; one record at 1500 running 1000 bp past the origin, with footprints on both sides."""
    import pysam
    from state.browser_state import BrowserState
    seq = "ACGT" * 500
    fa = tmp_path / "circ.fa"
    fa.write_text(">pW\n" + seq + "\n")
    pysam.faidx(str(fa))
    hdr = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "pW", "LN": 2000, "TP": "circular"}],
           "CO": ["MA-TYPES tf:footprint"]}
    path = tmp_path / "circ.bam"
    with pysam.AlignmentFile(str(path), "wb", header=hdr) as out:
        r = pysam.AlignedSegment(out.header)
        r.query_name, r.reference_id, r.reference_start, r.cigarstring, r.flag = "wrap", 0, start, f"{length}M", 0
        r.query_sequence, r.mapping_quality = (seq + seq)[start:start + length], 60
        if ma:
            r.set_tag("MA", ma, "Z")
        # footprints at reference 1550, 1600 (150 bp), 1800, 2100 (=100), 2200 (=200, 150 bp), 2350 (=350)
        r.set_tag("ns", array("I", list(ns)))
        r.set_tag("nl", array("I", list(nl)))
        out.write(r)
    pysam.index(str(path))
    st = BrowserState(None, None, None, None)
    assert st._load_fasta(str(fa)) is None
    return st, st.add_dataset("c", str(path), label="c").id


def test_e9_a_record_across_the_circular_origin_keeps_its_footprints_whole_spans(tmp_path, monkeypatch):
    from services import signal_evidence
    monkeypatch.setattr(signal_evidence, "request_min_footprints", lambda default=None: 0, raising=False)
    st, ds = _circular_state(tmp_path)
    anchor = {"id": "a1", "kind": "site", "chrom": "pW", "pos": 1675, "strand": ".", "label": "a1"}
    rules = sr.normalize_rule_set({"states": [{"id": "n", "label": "N", "targetLayers": ["footprint"],
                                               "sizeMin": 120, "window": {"from": -20, "to": 20}}]})
    for region in ({}, {"start": 1650, "end": 1700}):
        inp = rt.build_input(st, rules=rules, anchors=[anchor], dataset_ids=[ds], max_reads=-1, **region)
        assert not inp.get("clipped")
        calls = [tuple(c) for r in inp["reads"] for c in r["calls"]["footprint"]]
        assert (1600, 1750) in calls, calls
        assert _table(st, rules, anchor, ds, **region)[0] == [(1, 1)]


def test_e9_a_footprint_across_the_circular_seam_is_one_whole_call(tmp_path, monkeypatch):
    # a 150 bp footprint at query 430 -> reference [1930, 2080) runs across the origin of the 2 kb contig
    st, ds = _circular_state(tmp_path, ns=(50, 150, 300, 430, 700, 850), nl=(30, 40, 40, 150, 40, 40))
    anchor = {"id": "a1", "kind": "site", "chrom": "pW", "pos": 1980, "strand": ".", "label": "a1"}
    rules = sr.normalize_rule_set({"states": [{"id": "n", "label": "N", "targetLayers": ["footprint"],
                                               "sizeMin": 120, "window": {"from": -20, "to": 20}}]})
    inp = rt.build_input(st, rules=rules, anchors=[anchor], dataset_ids=[ds], max_reads=-1)
    assert inp["end"] > 2000 and not inp.get("clipped")          # a wrapped region
    calls = [tuple(c) for r in inp["reads"] for c in r["calls"]["footprint"]]
    assert calls.count((1930, 2080)) == 1 and not [c for c in calls if c[0] < 2080 < c[1] or c[0] < 1930 < c[1]], calls
    assert _table(st, rules, anchor, ds)[0] == [(1, 1)]


@pytest.mark.parametrize("prefetch", [1, 10])
def test_e10_a_tail_part_without_primary_calls_keeps_the_head_calls_whole_spans(tmp_path, prefetch):
    # record [1700, 2300) on the 2 kb circle: a 150 bp footprint at [1840, 1990); past the origin only an MA call
    st, ds = _circular_state(tmp_path, ns=(140,), nl=(150,), start=1700, length=600, ma="600;tf.:451-40;")
    st.config["prefetch_multiplier"] = prefetch
    anchor = {"id": "a1", "kind": "site", "chrom": "pW", "pos": 1850, "strand": ".", "label": "a1"}
    rules = sr.normalize_rule_set({"states": [{"id": "n", "label": "N", "targetLayers": ["footprint"],
                                               "sizeMin": 135, "window": {"from": -20, "to": 20}}]})
    from services.signal_evidence import analysis_min_footprints_default
    with analysis_min_footprints_default(0):
        assert _table(st, rules, anchor, ds, start=1740, end=1960) == ([(1, 1)], {})


def test_e10_a_lifted_row_is_never_read_with_its_spans():
    item = rt.read_to_input({"id": "r", "live_lift": {"x": 1}, "intervals": [[0, 40, 40]],
                             "source_intervals": [[-30, 40, 70]],
                             "layers": {"tf": {"intervals": [[0, 40, 40]], "source_intervals": [None]}}}, "d", 1000, 1040)
    assert item["calls"]["footprint"] == [[1000, 1040]] and item["calls"]["tf"] == [[1000, 1040]] and item["clipped"]


def test_e10_a_missing_layer_span_projects_as_its_interval():
    # a folded lifted row's family layer can carry None for a part without a span (supplementary): never a 422
    from services.working_sets import _project_layer_intervals
    out = _project_layer_intervals({"intervals": [[10, 40, 30], [60, 90, 30]], "source_intervals": [[0, 40, 40], None]},
                                   0, 100)
    assert out["source_intervals"] == [[0, 40, 40], [60, 90, 30]]


def test_e10_the_sequence_token_does_not_depend_on_how_the_path_is_spelled(tmp_path, monkeypatch):
    import pysam
    from services.reference_contract import active_reference
    from state.browser_state import BrowserState
    fa = tmp_path / "ref.fa"
    fa.write_text(">c\n" + "ACGT" * 100 + "\n")
    pysam.faidx(str(fa))
    monkeypatch.chdir(tmp_path)
    tokens = []
    for path in ("ref.fa", str(fa)):
        st = BrowserState(None, None, None, None)
        assert st._load_fasta(path) is None
        tokens.append(active_reference(st)["sequence"])
    assert tokens[0] and tokens[0] == tokens[1]


def test_e9_the_nq_filter_keeps_each_footprint_with_its_own_span():
    from state.browser_state import BrowserState
    st = BrowserState(None, None, None, None)
    ds = st.add_dataset("f", os.path.join(FIXTURES, "apply_then_ft062_fire.bam"), label="f").id
    anchor = {"id": "a1", "kind": "site", "chrom": "chrT", "pos": 320, "strand": ".", "label": "a1"}
    rules = sr.normalize_rule_set({"states": [{"id": "n", "label": "N", "targetLayers": ["footprint"],
                                               "sizeMin": 135, "window": {"from": -20, "to": 20}}]})
    def calls():
        inp = rt.build_input(st, rules=rules, anchors=[anchor], dataset_ids=[ds], max_reads=-1)
        assert not inp.get("clipped")
        return {r["id"]: {tuple(c) for c in r["calls"]["footprint"]} for r in inp["reads"]}

    before, whole = _table(st, rules, anchor, ds), calls()
    st.set_quality_filters([{"layer": "nuc", "quality_name": "nq", "min_value": 230}])
    st._broad_cache.clear()
    st._working_set_cache.clear()
    after, kept = _table(st, rules, anchor, ds), calls()
    assert before == after == ([(2, 2)], {})
    # the footprints the filter keeps are the same calls, each with its own whole span
    assert kept.keys() == whole.keys() and all(kept[k] and kept[k] <= whole[k] for k in kept), (kept, whole)


def test_e9_a_lifted_cut_call_is_counted_never_given_an_unmapped_span(tmp_path, monkeypatch):
    from test_live_lift_endpoints import lift_env as _env, _add  # noqa: F401
    from live_lift_fixtures import MAT, TARGET, make_record, write_bam, write_toy_sidecar
    import server as srv
    from plugins import init_context
    from services.lift import live_lift as ll
    from services.local_auth import auth_headers
    from starlette.testclient import TestClient

    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    ll.clear_selection_cache()
    ll.clear_primary_cache()
    old = srv.state
    srv.state = srv.BrowserState(None, None, None, None)
    init_context(srv.state)
    try:
        client = TestClient(srv.app, headers=auth_headers())
        manifest = write_toy_sidecar(tmp_path / "map")
        # source [100, 2100) -> target [1100, 3100); a 150 bp tf call at source [300, 450) -> target [1300, 1450)
        bam = write_bam(tmp_path / "src.bam", lambda h: [
            make_record(h, f"r{i}", MAT, 100, "2000M", tags=[("MA", "2000;tf.:201-150;", "Z")]) for i in range(2)],
            header_extra={"CO": ["MA-TYPES tf:footprint"]})
        did = _add(client, manifest, bam)["dataset"]["id"]
        anchor = {"id": "a1", "kind": "site", "chrom": TARGET, "pos": 1320, "strand": ".", "label": "a1"}
        rules = sr.normalize_rule_set({"states": [{"id": "t", "label": "T", "targetLayers": ["tf"], "sizeMin": 135,
                                                   "window": {"from": -20, "to": 20}}]})
        from services import signal_evidence
        monkeypatch.setattr(signal_evidence, "request_hide_uncalled", lambda default=True: False)
        inp = rt.build_input(srv.state, rules=rules, anchors=[anchor], dataset_ids=[did], max_reads=-1,
                             start=1300, end=1340)
        assert len(inp["reads"]) == 2                               # never left out
        assert inp.get("clipped") == {did: 2}                       # evaluated on the cut calls, and counted
        for r in inp["reads"]:
            assert [tuple(c[:2]) for c in r["calls"]["tf"]] == [(1300, 1340)]      # its cut part, never source spans
        # primary whole spans are never copied through a lift unmapped (e9 round: H1)
        from services.lift.compose import _REPLACED
        assert "source_intervals" in _REPLACED
    finally:
        srv.state = old
        init_context(old)
