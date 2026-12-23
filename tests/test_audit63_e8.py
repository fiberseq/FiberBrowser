"""Audit 63 e8 (FB 3.2 State rules, redesign): a call the region cuts is read whole from the loader itself. Under
State rules' working set (``unclipped_working_set``) every call carries its whole reference span (``source_intervals``,
primary and named layers) mapped through the record's own alignment, so no second read is made and a call's size and
centre never depend on how far the region reached. Real BAMs: an insertion, a short and a long deletion, a soft clip,
a call cut at both edges, and merged MA sections whose clipped order differs from their whole order."""
from __future__ import annotations

import pytest

from services import state_rules as sr
from services import state_rules_runtime as rt

A = {"id": "a1", "kind": "site", "chrom": "c", "pos": 1000, "strand": ".", "label": "a1"}
NONE = sr.normalize_rule_set({"states": []})


def _state(tmp_path, records, *, ns=False):
    """A BAM of ``records`` (name, start, cigar, query length, MA tag[, ns, nl]) on a 20 kb contig, loaded."""
    import pysam
    from state.browser_state import BrowserState
    fa = tmp_path / "ref.fa"
    fa.write_text(">c\n" + "\n".join("ACGT" * 20 for _ in range(250)) + "\n")
    pysam.faidx(str(fa))
    hdr = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "c", "LN": 20_000}],
           "CO": ["MA-TYPES tf:footprint"]}
    path = tmp_path / "e8.bam"
    with pysam.AlignmentFile(str(path), "wb", header=hdr) as out:
        for rec in sorted(records, key=lambda r: r[1]):
            name, start, cigar, qlen, ma = rec[:5]
            r = pysam.AlignedSegment(out.header)
            r.query_name, r.reference_id, r.reference_start, r.cigarstring, r.flag = name, 0, start, cigar, 0
            r.query_sequence, r.mapping_quality = "A" * qlen, 60
            if ma:
                r.set_tag("MA", ma, "Z")
            if len(rec) > 5:
                from array import array
                r.set_tag("ns", array("I", rec[5]))
                r.set_tag("nl", array("I", rec[6]))
            out.write(r)
    pysam.index(str(path))
    state = BrowserState(None, None, None, None)
    assert state._load_fasta(str(fa)) is None
    return state, state.add_dataset("e8", str(path), label="e8").id


def _calls(state, ds, start, end, layer="tf", rules=NONE, anchors=(A,)):
    inp = rt.build_input(state, rules=rules, anchors=list(anchors), dataset_ids=[ds], start=start, end=end,
                         max_reads=-1)
    assert not inp.get("clipped"), inp.get("clipped")
    return {r["id"]: sorted(tuple(c) for c in r["calls"].get(layer, [])) for r in inp["reads"]}


def test_e8_an_insertion_inside_a_call_keeps_its_mapped_span_in_any_region(tmp_path):
    # 200M30I200M at 770: a 130-base call (query 200..330) starting inside the insertion maps to [970, 1070).
    st, ds = _state(tmp_path, [("ins", 770, "200M30I200M", 430, "430;tf.:201-130;")])
    for lo, hi in ((600, 1400), (930, 1070), (1000, 1200), (1010, 1020)):
        assert _calls(st, ds, lo, hi) == {"ins": [(970, 1070)]}, (lo, hi)


def test_e8_a_short_deletion_inside_a_call_keeps_its_reference_span(tmp_path):
    # 300M20D300M at 700: a 100-base call over query 250..350 spans the 20 bp deletion: [950, 1070) on the reference.
    st, ds = _state(tmp_path, [("del", 700, "300M20D300M", 600, "600;tf.:251-100;")])
    for lo, hi in ((600, 1400), (960, 1065), (1000, 1100)):
        assert _calls(st, ds, lo, hi) == {"del": [(950, 1070)]}, (lo, hi)


def test_e8_a_long_deletion_splits_a_call_into_its_pieces_in_every_region(tmp_path):
    # 300M5000D300M at 700: the call over query 250..350 is split at the deletion, as the display splits it.
    st, ds = _state(tmp_path, [("big", 700, "300M5000D300M", 600, "600;tf.:251-100;")])
    wide = _calls(st, ds, 600, 7000)
    assert wide == {"big": [(950, 1000), (6000, 6050)]}
    assert _calls(st, ds, 960, 990) == {"big": [(950, 1000)]}
    assert _calls(st, ds, 6010, 6040) == {"big": [(6000, 6050)]}


def test_e8_a_call_partly_in_a_soft_clip_keeps_its_aligned_span(tmp_path):
    # 50S400M at 900: a 100-base call over query 20..120 has its aligned part at [900, 970).
    st, ds = _state(tmp_path, [("clip", 900, "50S400M", 450, "450;tf.:21-100;")])
    wide = _calls(st, ds, 800, 1400)
    assert _calls(st, ds, 910, 960) == wide == {"clip": [(900, 970)]}


def test_e8_a_call_cut_at_both_edges_is_read_whole_and_sized_by_its_whole_span(tmp_path):
    st, ds = _state(tmp_path, [("both", 500, "1000M", 1000, "1000;tf.:401-200;")])     # [900, 1100)
    assert _calls(st, ds, 960, 1040) == {"both": [(900, 1100)]}
    rules = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 180,
                                               "sizeMax": 500, "window": {"from": -20, "to": 20}}]})
    one = rt.label(st, rules=rules, anchors=[A], dataset_ids=[ds], start=960, end=1040, layers=False)
    two = rt.label(st, rules=rules, anchors=[A, dict(A, id="a2", pos=5000)], dataset_ids=[ds], layers=False)
    k = [next((r["k"], r["n"]) for r in t["table"] if r["anchor"] == "a1") for t in (one, two)]
    assert k[0] == k[1] == (1, 1) and not one["clipped"]


def test_e8_a_primary_footprint_cut_by_the_region_is_read_whole(tmp_path):
    # ns/nl footprints (the primary layer): one of 200 bases at query 400 -> [900, 1100).
    st, ds = _state(tmp_path, [("prim", 500, "1000M", 1000, None, [50, 150, 250, 400, 700, 800, 900],
                                [40, 40, 40, 200, 40, 40, 40])])
    assert _calls(st, ds, 950, 1150, layer="footprint") == {"prim": [(900, 1100)]}
    assert _calls(st, ds, 500, 1500, layer="footprint") == {"prim": [(550, 590), (650, 690), (750, 790), (900, 1100),
                                                                     (1200, 1240), (1300, 1340), (1400, 1440)]}


def test_e8_merged_ma_sections_whose_clipped_order_differs_keep_their_own_spans(tmp_path):
    # tf+ [9100, 10095) and tf- [9200, 10075): cut at 9300 both clip to start 9300 and sort by their clipped ends.
    st, ds = _state(tmp_path, [("two", 0, "15000M", 15000, "15000;tf+:9101-995;tf-:9201-875;")])
    want = {"two": [(9100, 10095), (9200, 10075)]}
    assert _calls(st, ds, 9300, 10200) == _calls(st, ds, 9000, 10200) == want
    rules = sr.normalize_rule_set({"states": [{"id": "tf", "label": "T", "targetLayers": ["tf"],
                                               "window": {"from": -20, "to": 20}}]})
    anchor = dict(A, pos=10070)
    one = rt.label(st, rules=rules, anchors=[anchor], dataset_ids=[ds], layers=False)
    two = rt.label(st, rules=rules, anchors=[anchor, dict(A, id="a2", pos=11070)], dataset_ids=[ds], layers=False)
    k = [next((r["k"], r["n"]) for r in t["table"] if r["anchor"] == "a1") for t in (one, two)]
    assert k[0] == k[1] == (1, 1)


def test_e8_the_hub_fallback_reads_the_same_whole_calls(tmp_path):
    st, ds = _state(tmp_path, [("both", 500, "1000M", 1000, "1000;tf.:401-200;")])
    rules = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 180,
                                               "sizeMax": 500, "window": {"from": -20, "to": 20}}]})
    hit = {"stateSpec": {"rules": rules, "anchor": A, "state": "big", "mode": "rules"}, "datasets": [ds],
           "start": 1000, "end": 1001}
    states, *_ = rt.hub_states(st, hit)
    assert list(states.values()) == ["1"]


def test_e8_the_display_working_set_carries_no_whole_spans(tmp_path):
    st, ds = _state(tmp_path, [("both", 500, "1000M", 1000, "1000;tf.:401-200;")])
    shown = st.build_working_set(ds, "c", 960, 1040, include_methylation=False, include_layers=True)
    assert all("source_intervals" not in (r.get("layers") or {}).get("tf", {}) for r in shown.reads)
    mine = rt.unclipped_working_set(st, ds, "c", 960, 1040, include_methylation=False, include_layers=True)
    assert [r["layers"]["tf"]["source_intervals"] for r in mine.reads] == [[[-60, 140, 200]]]
    shown = st.build_working_set(ds, "c", 960, 1040, include_methylation=False, include_layers=True)
    assert all("source_intervals" not in (r.get("layers") or {}).get("tf", {}) for r in shown.reads)
    assert [r["id"] for r in shown.reads] == [r["id"] for r in mine.reads]


@pytest.mark.parametrize("hide", [False, True])
def test_e8_the_same_reads_as_the_display_under_its_filters(tmp_path, hide):
    st, ds = _state(tmp_path, [("a", 500, "1000M", 1000, "1000;tf.:401-200;"),
                               ("b", 600, "1000M", 1000, None, [100], [60])])
    shown = st.build_working_set(ds, "c", 960, 1040, include_methylation=False, include_layers=True,
                                 hide_uncalled=hide)
    mine = rt.unclipped_working_set(st, ds, "c", 960, 1040, include_methylation=False, include_layers=True,
                                    hide_uncalled=hide)
    assert sorted(r["id"] for r in shown.reads) == sorted(r["id"] for r in mine.reads)
