"""Carriers of a graph insertion and Quantify on graph bounds (3.2 graph-panel interactions,
services/graph_panel/carriers.py).

Synthetic: options and their refusals, feature ids, per-path carriage from helper-shaped tiles (heterozygous,
homozygous, unresolved), bounds per part, the spanning rule, groups (a dataset with no non-carriers shows its
carriers alone; nothing is substituted), per-read units (the opening share, layers), the profile axis, and the twin's
table over carrier groups (graph_golden.json, shared with frontend/src/features/windowQuant/graphTwinGolden.test.ts).

Real (skipped without FIBERBROWSER_TEST_GRAPH_HELPER, FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE, FIBERBROWSER_TEST_LIFT_BAM,
FIBERBROWSER_TEST_LIFT_MAP; the native checks also need FIBERBROWSER_TEST_LIFT_NATIVE): the demo slice's heterozygous
insertion of at least 300 bp is found by rule; native CIGAR carriers agree with the lifted path's carriage read for
read; with spanning on, non-carriers equal the graph run's "not a carrier" (-2) rows.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from services.graph_panel import carriers as gcar
from services.graph_panel import columns as gc

ROOT = Path(__file__).resolve().parent
GRAPH_INPUT = ROOT / "fixtures" / "window_quant" / "graph_input.json"
GRAPH_GOLDEN = ROOT / "fixtures" / "window_quant" / "graph_golden.json"


# ── Helper-shaped tiles ─────────────────────────────────────────────────────

def occ(oid, node, span, clip, reverse=False):
    return {"id": oid, "fragment": "f", "node": node, "handle": f"h{node}", "reverse": reverse,
            "path_span": {"start": span[0], "end": span[1]}, "clip": {"start": clip[0], "end": clip[1]}}


def path(binding, occs):
    return {"binding": binding, "windows": [], "complete": True, "occurrences": occs,
            "coverage": [{"span": {"start": 0, "end": 1}, "kind": "covered"}], "plan": None}


def topo(nodes, paths):
    return {"nodes": [{"id": n, "length": ln, "selected": True, "context": False} for n, ln in nodes.items()],
            "edges": [], "paths": paths, "complete": True, "summaries": [], "direct_matches": []}


class FakeReg:
    bindings = [{"key": "target"}, {"key": "mat"}, {"key": "pat"}]
    maps = [{"target": "target", "source": "mat"}, {"target": "target", "source": "pat"}]

    def binding(self, key):
        return {"key": key, "path": {"contig": "chr3" if key == "target" else key}}


TARGET = path("target", [occ("t1", "a", (1000, 1100), (0, 100)), occ("t2", "b", (1100, 1200), (0, 100))])


def region(paths: dict, start=1000, end=1200):
    results = {b: [topo({"a": 100, "b": 100, "i": 30, "j": 20, "k": 5}, [TARGET, p])] for b, p in paths.items()}
    allres = [r for rs in results.values() for r in rs]
    target_occs = gc.merge_occurrences(allres, "target")
    path_occs = {b: gc.merge_occurrences(rs, b) for b, rs in results.items()}
    cells = {b: {start // gc.CELL_BP: rs[0]} for b, rs in results.items()}
    obs = [gc.Observation(b, b) for b in paths]
    return gc.region_columns(0, start, end, "target", target_occs, obs, path_occs, cells, insertions=True,
                             binding_order=["target", "mat", "pat"])


MAT_INS = path("mat", [occ("m1", "a", (5000, 5100), (0, 100)), occ("m2", "i", (5100, 5130), (0, 30)),
                       occ("m3", "b", (5130, 5230), (0, 100))])
PAT_REF = path("pat", [occ("p1", "a", (7000, 7100), (0, 100)), occ("p2", "b", (7100, 7200), (0, 100))])
PAT_INS = path("pat", [occ("p1", "a", (7000, 7100), (0, 100)), occ("p2", "i", (7100, 7130), (0, 30)),
                       occ("p3", "b", (7130, 7230), (0, 100))])
PAT_OTHER = path("pat", [occ("p1", "a", (7000, 7100), (0, 100)), occ("p2", "j", (7100, 7120), (0, 20)),
                         occ("p3", "b", (7120, 7220), (0, 100))])


# ── Options and identities ──────────────────────────────────────────────────

def test_options_default_every_tunable_and_refuse_bad_values():
    o = gcar.normalize_options(None)
    assert o == gcar.DEFAULTS
    assert (o["part"], o["junction"], o["margin"], o["opening_bp"], o["axis"], o["spanning"]) == \
        ("interior", 150, 50, 150, "scaled", False)
    assert gcar.normalize_options({"axis": "bp", "spanning": True, "margin": 0})["axis"] == "bp"
    for bad in ({"part": "nodes"}, {"axis": "log"}, {"junction": 0}, {"flank": 0}, {"native_partial_bp": 0}, {"spanning": "yes"}, {"nope": 1},
                {"min_allele_fraction": 0}, {"size_from": 90, "size_to": 10}):
        with pytest.raises(gcar.CarrierError):
            gcar.normalize_options(bad)


def test_feature_ids_and_positions_name_an_insertion_only():
    fid = gcar.feature_id("grch38_chr3", 1099, 1100, ["i"])
    assert gcar.parse_feature(fid) == ("grch38_chr3", 1099, 1100, gcar.node_digest(["i"]))
    assert gcar.parse_feature({"target": "t", "position": 1100}) == ("t", 1099, 1100, None)
    for bad in ("del:t:1-5", {"target": "t", "lo": 10, "hi": 20}, {"position": 5}, 7):
        with pytest.raises(gcar.CarrierError):
            gcar.parse_feature(bad)


# ── Carriage per path ───────────────────────────────────────────────────────

def test_heterozygous_insertion_carrier_interior_and_non_carrier_junction():
    rc = region({"mat": MAT_INS, "pat": PAT_REF})
    [f] = gcar.insertion_features(FakeReg(), "target", rc, ["mat", "pat"])
    assert (f["lo"], f["hi"], f["position"], f["bp"], f["zygosity"]) == (1099, 1100, 1100, 30, "heterozygous")
    assert f["paths"]["mat"] == {"status": "carrier", "interior": [5100, 5130], "reverse": False, "bp": 30}
    assert f["paths"]["pat"] == {"status": "non-carrier", "junction": 7100, "reverse": False, "bp": 0}
    assert f["id"] == gcar.feature_id("target", 1099, 1100, ["i"])
    assert gcar.insertion_features(FakeReg(), "target", rc, ["mat", "pat"], min_bp=31) == []


def test_homozygous_and_other_alleles_are_told_apart():
    [hom] = gcar.insertion_features(FakeReg(), "target", region({"mat": MAT_INS, "pat": PAT_INS}), ["mat", "pat"])
    assert hom["zygosity"] == "homozygous" and hom["non_carrier_paths"] == []
    feats = gcar.insertion_features(FakeReg(), "target", region({"mat": MAT_INS, "pat": PAT_OTHER}), ["mat", "pat"])
    ins = next(f for f in feats if f["id"] == gcar.feature_id("target", 1099, 1100, ["i", "j"]))
    # PAT walks other inserted sequence at the same anchor: both pieces join one insertion at the anchor.
    assert ins["paths"]["mat"]["status"] == "carrier" and ins["paths"]["pat"]["status"] == "carrier"


def test_a_path_with_a_much_shorter_allele_carries_another_allele_not_this_one():
    short = path("pat", [occ("p1", "a", (7000, 7100), (0, 100)), occ("p2", "k", (7100, 7105), (0, 5)),
                         occ("p3", "b", (7105, 7205), (0, 100))])
    feats = gcar.insertion_features(FakeReg(), "target", region({"mat": MAT_INS, "pat": short}), ["mat", "pat"])
    [f] = [x for x in feats if x["lo"] == 1099]
    assert f["paths"]["pat"]["status"] == "other" and f["paths"]["pat"]["bp"] == 5
    assert f["carrier_paths"] == ["mat"] and f["non_carrier_paths"] == []
    # With a lower share required, the 5 bp allele carries it (a parameter, as the native rule's).
    [g] = [x for x in gcar.insertion_features(FakeReg(), "target", region({"mat": MAT_INS, "pat": short}), ["mat", "pat"],
                                               min_fraction=0.1) if x["lo"] == 1099]
    assert g["paths"]["pat"]["status"] == "carrier"


def test_a_path_missing_an_anchor_base_is_unresolved_not_a_non_carrier():
    clipped = path("pat", [occ("p1", "a", (7000, 7090), (0, 90)), occ("p2", "b", (7100, 7200), (0, 100))])
    rc = region({"mat": MAT_INS, "pat": clipped})
    [f] = gcar.insertion_features(FakeReg(), "target", rc, ["mat", "pat"])
    assert f["paths"]["pat"]["status"] == "unresolved"
    assert f["zygosity"] == "homozygous"     # no path proven to lack it


# ── Bounds and eligibility ──────────────────────────────────────────────────

def test_bounds_per_part_for_carriers_and_non_carriers():
    o = gcar.normalize_options({"flank": 100, "junction": 20})
    car = {p: gcar.bound_of("interior", [500, 530], p, o) for p in gcar.PARTS}
    assert car["interior"]["bound"] == [[500, 530]] and car["interior"]["flanks"] == [[400, 500], [530, 630]]
    assert car["site"]["bound"] == [[400, 630]]
    assert car["junction"]["bound"] == [[480, 550]]          # the two breakpoints' windows overlap: one interval
    assert car["flanks"]["bound"] == [[400, 500], [530, 630]]
    non = gcar.bound_of("junction", [700], "interior", o)
    assert non["bound"] == [[680, 720]] and non["words"] == "junction ± 20 bp" and non["view"] == [580, 820]


def test_spanning_rule_follows_the_checkbox_with_its_margin():
    bound = [[500, 530]]
    assert gcar.covers([[520, 900]], bound, spanning=False, margin=50)
    assert not gcar.covers([[520, 900]], bound, spanning=True, margin=50)
    assert gcar.covers([[450, 580]], bound, spanning=True, margin=50)
    assert not gcar.covers([[451, 580]], bound, spanning=True, margin=50)
    assert gcar.covers([[451, 580]], bound, spanning=True, margin=0)
    assert not gcar.covers([[600, 900]], bound, spanning=False, margin=50)


def _rec(start, cigar):
    import pysam
    r = pysam.AlignedSegment()
    r.query_name, r.reference_id, r.reference_start = "q", 0, start
    r.cigarstring = cigar
    r.query_sequence = "A" * sum(int(n) for n, op in __import__("re").findall(r"(\d+)([MIS=X])", cigar))
    return r


def test_native_cigar_evidence_has_no_hidden_floor_and_adds_split_pieces():
    j, W = 1000, 50
    assert gcar._record_evidence(_rec(900, "100M5I100M"), j, W) == (5, 0)            # 5 bp at the boundary
    assert gcar._record_evidence(_rec(900, "98M6I4M6I100M"), j, W) == (12, 0)       # split pieces add up
    assert gcar._record_evidence(_rec(800, "100M5I200M"), j, W) == (0, 0)           # 100 bp away: outside
    assert gcar._record_evidence(_rec(900, "106M400S"), j, W) == (0, 400)          # ends in the insertion, clipped
    assert gcar._record_evidence(_rec(992, "300S200M"), j, W) == (0, 300)


def test_allele_share_rounds_up_and_insertions_do_not_break_coverage():
    assert gcar.allele_need(301, 0.5) == 151 and gcar.allele_need(300, 0.5) == 150 and gcar.allele_need(1, 0.5) == 1
    # A 1 bp insertion splits pysam blocks but not the reference coverage.
    assert gcar._contiguous([(900, 1000), (1000, 1100)]) == [[900, 1100]]
    assert gcar._contiguous([(900, 1000), (1010, 1100)]) == [[900, 1000], [1010, 1100]]


def test_native_evidence_is_keyed_by_library_and_read_name():
    events = {("/a.bam", "q1"): {"evidence": "cigar"}, ("/b.bam", "q1"): {"evidence": None, "crosses": True}}
    assert gcar._native_lookup(events, {"id": "q1", "library_id": "/a.bam"}, ["/a.bam", "/b.bam"])["evidence"] == "cigar"
    assert gcar._native_lookup(events, {"id": "q1", "library_id": "/b.bam"}, ["/a.bam", "/b.bam"])["evidence"] is None
    assert gcar._native_lookup(events, {"id": "q1"}, ["/a.bam", "/b.bam"]) == {}      # ambiguous without a library
    assert gcar._native_lookup({("/a.bam", "q1"): {"evidence": "clip"}}, {"id": "q1"}, ["/a.bam"])["evidence"] == "clip"



def test_native_evidence_ignores_records_the_read_track_hides(tmp_path, analyses_with_all_reads):
    """3.1.3's read filters per record: a hidden QC-fail (or duplicate) piece of a read gives that read no insertion
    evidence; shown, it does (Codex merge round 1). The synthetic records carry no footprint calls: All reads."""
    import pysam
    from types import SimpleNamespace
    from services import signal_evidence as se
    path = str(tmp_path / "n.bam")
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "c1", "LN": 5000}]}
    with pysam.AlignmentFile(path, "wb", header=header) as out:
        for name, flag, cigar in (("q1", 0, "1000M"), ("q1", 2048 | 512, "500M60I500M")):
            r = pysam.AlignedSegment()
            r.query_name, r.flag, r.reference_id, r.reference_start, r.mapping_quality = name, flag, 0, 500, 60
            r.cigarstring = cigar
            r.query_sequence = "A" * r.infer_query_length()
            out.write(r)
    pysam.index(path)
    o = {"min_allele_fraction": 0.5, "native_partial_bp": 20, "native_window": 50}
    ds = SimpleNamespace(paths=[path])
    lib = str(Path(path).resolve())
    hidden = gcar._native_events(ds, "c1", 1000, 60, o)
    assert hidden[(lib, "q1")]["evidence"] is None
    token = se._include_qcfail.set(True)   # "Show QC-fail reads"
    try:
        shown = gcar._native_events(ds, "c1", 1000, 60, o)
        assert shown[(lib, "q1")]["evidence"] == "cigar"
    finally:
        se._include_qcfail.reset(token)


# ── Groups ──────────────────────────────────────────────────────────────────

def _obs(ds, label, binding, status, kind="graph"):
    return {"dataset": ds, "label": label, "kind": kind, "binding": binding, "hap": binding.upper(), "path_status": status,
            "bound": {"words": "interior" if status == "carrier" else "junction ± 150 bp", "bp": 30},
            "counts": {"carrier": 0, "non-carrier": 0, "not covering": 0}}


def test_groups_leave_out_empty_groups_and_never_substitute_other_reads():
    o = gcar.normalize_options(None)
    obs = [_obs("A", "sample A", "mat", "carrier"), _obs("A", "sample A", "pat", "non-carrier"),
           _obs("B", "sample B", "mat", "carrier")]
    reads = {("A", "r1"): ("carrier", "mat"), ("A", "r2"): ("non-carrier", "pat"), ("B", "r3"): ("carrier", "mat")}
    groups, assign = gcar.build_groups("carriers-datasets", obs, reads, o)
    assert [g["id"] for g in groups] == ["gc:A:carrier", "gc:A:non-carrier", "gc:B:carrier"]
    assert groups[0]["title"] == "sample A · carriers (interior)"
    assert groups[1]["title"] == "sample A · non-carriers (junction ± 150 bp)"
    assert assign["graph-carriers|A"] == {"r1": 1, "r2": 0} and assign["graph-carriers|B"] == {"r3": 1}
    pooled, _ = gcar.build_groups("carriers", obs, reads, o)
    assert [(g["id"], len(g["match"])) for g in pooled] == [("gc:all:carrier", 2), ("gc:all:non-carrier", 1)]
    haps, _ = gcar.build_groups("haplotype-datasets", obs, reads, o)
    assert [g["title"] for g in haps] == ["sample A · MAT", "sample A · PAT", "sample B · MAT"]
    notes = gcar._notes([{**obs[2], "counts": {"carrier": 5, "non-carrier": 0, "not covering": 1}}], {"zygosity": "heterozygous"})
    assert notes == ["No non-carriers are present in sample B: every read covering this insertion carries it, "
                     "so its carriers are shown on their own."]


# ── Units and the profile ───────────────────────────────────────────────────

def _row(start, end, msp=(), nuc=()):
    return {"id": "r", "aligned_blocks": [[start, end]], "intervals": [],
            "layers": {"msp": {"intervals": [list(x) for x in msp]}, "nuc": {"intervals": [list(x) for x in nuc]}}}


def test_opening_share_needs_a_call_of_the_threshold_length_overlapping_the_bound():
    o = gcar.normalize_options({"flank": 100})
    defs = gcar.measure_defs([gcar.OPENING_MEASURE, "layer:fire", "layer:nuc"], o)
    bd = gcar.bound_of("interior", [500, 530], "interior", o)
    # offset 0: interval coordinates are absolute here. A 160 bp MSP over the bound; a 40 bp MSP in the left flank.
    r = _row(300, 800, msp=[(420, 460), (510, 670)], nuc=[(300, 420)])
    u = gcar.read_units(r, 0, bd, defs, o)
    assert u[gcar.OPENING_MEASURE] == [1, 1, 1, 1, 1, 1]
    assert u["layer:fire"][:2] == [20, 30] and u["layer:fire"][2:4] == [40 + 100, 200]
    short = _row(300, 800, msp=[(510, 600)])
    assert gcar.read_units(short, 0, bd, defs, o)[gcar.OPENING_MEASURE][0] == 0
    assert gcar.read_units(short, 0, bd, gcar.measure_defs([gcar.OPENING_MEASURE], gcar.normalize_options({"opening_bp": 90})),
                           gcar.normalize_options({"opening_bp": 90}))[gcar.OPENING_MEASURE][0] == 1
    with pytest.raises(gcar.CarrierError, match="later release"):
        gcar.measure_defs(["fp:class1"], o)


def test_profile_axis_scaled_interior_or_bp_from_the_left_breakpoint():
    o = gcar.normalize_options({"flank": 100, "flank_bins": 2, "interior_bins": 4})
    groups = [{"id": "g", "title": "g", "dataset": "A", "match": [{"dataset": "A", "panelKey": "k", "cluster": None}]}]
    defs = gcar.measure_defs(["layer:fire"], o)
    car = gcar.bound_of("interior", [500, 540], "interior", o)
    non = gcar.bound_of("junction", [900], "interior", o)
    rows = {("A", "c"): (_row(300, 800, msp=[(500, 510)]), 0, car, "carrier", "mat"),
            ("A", "n"): (_row(700, 1100, msp=[(850, 900)]), 0, non, "non-carrier", "pat")}
    p = gcar.profile(rows, groups, {}, defs, o, 40)
    assert p["axis"] == "scaled" and [b["seg"] for b in p["bins"]] == ["left"] * 2 + ["interior"] * 4 + ["right"] * 2
    [s] = p["series"]
    # interior bins: only the carrier (40 bp in 4 bins of 10 bp; the first fully accessible); left flank second bin:
    # the carrier [450, 500) has none, the non-carrier [850, 900) is all accessible.
    assert s["values"][2:6] == [1.0, 0.0, 0.0, 0.0] and s["values"][1] == 0.5
    pb = gcar.profile(rows, groups, {}, defs, gcar.normalize_options({"flank": 100, "flank_bins": 2, "interior_bins": 4, "axis": "bp"}), 80)
    # bp from the left breakpoint up to the longest allele (80 bp): the 40 bp allele fills the first two bins only.
    assert pb["axis"] == "bp" and pb["series"][0]["values"][2:6] == [0.5, 0.0, None, None]


def test_profile_bins_are_oriented_on_the_target_for_reverse_paths():
    """A carrier on a path that runs against the target pools with a forward carrier at homologous positions: its
    flanks swap sides and its interior is read from the other end."""
    o = gcar.normalize_options({"flank": 100, "flank_bins": 1, "interior_bins": 2})
    groups = [{"id": "g", "title": "g", "dataset": "A", "match": [{"dataset": "A", "panelKey": "k", "cluster": None}]}]
    defs = gcar.measure_defs(["layer:fire"], o)
    # Forward: accessible over the interior's first half (target-left half) and the left flank.
    fwd = gcar.bound_of("interior", [500, 540], "interior", o, False)
    # Reverse: the same biology mirrored on its own coordinates (target-left = path-right).
    rev = gcar.bound_of("interior", [2000, 2040], "interior", o, True)
    rows_f = {("A", "f"): (_row(300, 800, msp=[(400, 520)]), 0, fwd, "carrier", "mat")}
    rows_r = {("A", "r"): (_row(1800, 2300, msp=[(2020, 2140)]), 0, rev, "carrier", "pat")}
    pf = gcar.profile(rows_f, groups, {}, defs, o, 40)["series"][0]["values"]
    pr = gcar.profile(rows_r, groups, {}, defs, o, 40)["series"][0]["values"]
    assert pf == pr == [1.0, 1.0, 0.0, 0.0]


# ── The twin's table over carrier groups (shared golden) ────────────────────

def test_twin_table_over_carrier_groups_matches_the_shared_golden():
    from services import window_quant as wq
    data = json.loads(GRAPH_INPUT.read_text())
    golden = json.loads(GRAPH_GOLDEN.read_text())
    for case in data["cases"]:
        o = gcar.normalize_options(case.get("options"))
        reads = {(k.split("\u0001")[0], k.split("\u0001")[1]): tuple(v) for k, v in case["reads"].items()}
        groups, assign = gcar.build_groups(case["comparison"], case["observations"], reads, o)
        assert groups == case["groups"], case["name"]
        assert assign == case["assignments"], case["name"]
        spec = wq.normalize_spec(case["spec"])
        defs = gcar.measure_defs(case["measures"], o)
        assert defs == case["defs"], case["name"]    # the browser computes with these defs (the server sends them)
        measures = [(d, {"units": case["units"][d["id"]]}) for d in defs]
        result = wq.compute_quant(spec, measures, groups, assign, case["boundsBp"], spec["seed"])
        got = json.loads(json.dumps({"result": result, "tsv": wq.quant_tsv(result, [])}, default=float),
                         parse_constant=lambda c: None)
        _close(got, golden[case["name"]], case["name"])


def _close(a, b, where):
    if isinstance(a, dict):
        # JSON.stringify drops undefined keys: a key one side leaves out is None on the other.
        for k in set(a) | set(b):
            _close(a.get(k), b.get(k), f"{where}.{k}")
    elif isinstance(a, list):
        assert len(a) == len(b), where
        for i, (x, y) in enumerate(zip(a, b)):
            _close(x, y, f"{where}[{i}]")
    elif (isinstance(a, float) or isinstance(b, float)) and a is not None and b is not None:
        assert abs(a - b) <= 1e-9 * max(1.0, abs(b)), f"{where}: {a} != {b}"
    else:
        assert a == b, f"{where}: {a!r} != {b!r}"


# ── Real data (the HG002 demo slice) ────────────────────────────────────────

HELPER = os.environ.get("FIBERBROWSER_TEST_GRAPH_HELPER", "").strip()
HPRC = os.environ.get("FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE", "").strip()
WINDOW = (128_630_000, 128_680_000)   # the demo slice's graph window (the public AluY example is inside it)


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    bam, manifest = os.environ.get("FIBERBROWSER_TEST_LIFT_BAM", ""), os.environ.get("FIBERBROWSER_TEST_LIFT_MAP", "")
    if not (HELPER and os.path.isfile(HELPER) and HPRC and Path(HPRC).is_dir() and bam and Path(bam).is_file()
            and manifest and Path(manifest).is_file()):
        pytest.skip("Set FIBERBROWSER_TEST_GRAPH_HELPER, FIBERBROWSER_TEST_GRAPH_HPRC_PACKAGE, FIBERBROWSER_TEST_LIFT_BAM "
                    "and FIBERBROWSER_TEST_LIFT_MAP")
    from services.graph_panel import analysis, service
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FIBERBROWSER_GRAPH_HELPER", HELPER)
        mp.setenv("FIBERBROWSER_GRAPH_REGISTRY", str(tmp_path_factory.mktemp("graph") / "registry.json"))
        mp.delenv("FIBERBROWSER_GRAPH_PACKAGES", raising=False)
        mp.setenv("FIBERBROWSER_LIVE_LIFT", "1")
        service.reset_for_tests()
        analysis.clear_caches()
        from plugins import init_context
        from services.lift.registration import add_live_lift_dataset
        from state.browser_state import BrowserState
        st = BrowserState(None, None, None, None)
        init_context(st)
        st.max_working_reads = 10000
        assert add_live_lift_dataset(st, paths=[bam], manifest=manifest, dataset_id="lifted")["success"]
        native = os.environ.get("FIBERBROWSER_TEST_LIFT_NATIVE", "")
        if native and Path(native).is_file():
            st.add_dataset("native", native, "native")
            # A native dataset binds the graph target when the main reference's contig has the target's length.
            from types import SimpleNamespace
            # (chr1 first: a native BAM binds every target it shares, and the feature names which one.)
            st.chroms = [SimpleNamespace(name="chr1", size=248_956_422), SimpleNamespace(name="chr3", size=198_295_559)]
        yield st
        service.reset_for_tests()
        analysis.clear_caches()


def _arun(fn):
    from services.graph_panel import service

    async def main():
        try:
            await service.ensure_ready()
            reg = service.registry().list()
            reg = service.registry().get(reg[0]["id"]) if reg else await asyncio.to_thread(
                service.registry().register, service.helper_status().path, HPRC)
            return await fn(reg)
        finally:
            await service.shutdown()
    return asyncio.run(main())


def _het_insertion(st):
    async def go(reg):
        feats = await gcar.list_features(reg, "grch38_chr3", *WINDOW, min_bp=300)
        return reg, feats
    reg, feats = _arun(go)
    het = [f for f in feats if f["zygosity"] == "heterozygous" and f["bp"] >= 300]
    assert het, "the demo slice has a heterozygous insertion of at least 300 bp"
    assert any(f["zygosity"] == "homozygous" and f["bp"] > 2000 for f in feats)   # the public AluY example
    return het[0]


def _payload(st, feature, **options):
    async def go(reg):
        target, lo, hi, digest = gcar.parse_feature(feature["id"])
        feat = await gcar.resolve(reg, target, lo, hi, digest)
        return await asyncio.to_thread(gcar.carriers_payload, st, reg, feat, None, gcar.normalize_options(options))
    return _arun(go)


def test_real_heterozygous_insertion_native_cigar_agrees_with_the_lifted_path(demo):
    if "native" not in demo.datasets:
        pytest.skip("Set FIBERBROWSER_TEST_LIFT_NATIVE")
    f = _het_insertion(demo)
    out = _payload(demo, f)
    lifted = {r["id"]: r["status"] for r in out["reads"] if r["dataset"] == "lifted"}
    native = {r["id"]: r["status"] for r in out["reads"] if r["dataset"] == "native"}
    both = {q for q in native if native[q] != "not covering" and lifted.get(q, "not covering") != "not covering"}
    assert len(both) >= 40, [(ob["dataset"], ob["binding"], ob["path_status"], ob["counts"]) for ob in out["observations"]]
    assert all(native[q] == lifted[q] for q in both)
    counts = {s: sum(1 for q in both if native[q] == s) for s in ("carrier", "non-carrier")}
    assert counts["carrier"] >= 20 and counts["non-carrier"] >= 20


def test_real_homozygous_insertion_has_no_native_non_carriers(demo):
    """At the public AluY (every path carries it) native reads ending in the insertion with part of it clipped are
    partial evidence (not covering), never non-carriers: the same molecules are carriers on their lifted paths."""
    if "native" not in demo.datasets:
        pytest.skip("Set FIBERBROWSER_TEST_LIFT_NATIVE")
    async def go(reg):
        return await gcar.list_features(reg, "grch38_chr3", *WINDOW, min_bp=2000)
    [hom] = [f for f in _arun(go) if f["zygosity"] == "homozygous"]
    out = _payload(demo, hom)
    lifted = {r["id"]: r["status"] for r in out["reads"] if r["dataset"] == "lifted"}
    native = [r for r in out["reads"] if r["dataset"] == "native"]
    assert sum(r["status"] == "carrier" for r in native) >= 40
    assert [r["id"] for r in native if r["status"] == "non-carrier"] == []
    assert all(lifted.get(r["id"], "not covering") in ("carrier", "not covering") for r in native if r["status"] == "carrier")
    assert out["notes"] and "No non-carriers are present" in out["notes"][0]

    async def quant(reg):
        target, lo, hi, digest = gcar.parse_feature(hom["id"])
        feat = await gcar.resolve(reg, target, lo, hi, digest)
        return await asyncio.to_thread(gcar.quantify_payload, demo, reg, feat, {"compute": True}, gcar.normalize_options(None))
    q = _arun(quant)
    # Carriers only: no non-carrier group, no comparison, no test of equal shares (the twin as the card).
    assert q["noComparison"] is True and not any(g["id"].endswith(":non-carrier") for g in q["groups"])
    assert all(t is None for t in q["result"]["tests"].values())

    async def quant_sum(reg):
        target, lo, hi, digest = gcar.parse_feature(hom["id"])
        feat = await gcar.resolve(reg, target, lo, hi, digest)
        return await asyncio.to_thread(gcar.quantify_payload, demo, reg, feat, {"compute": True, "spec": {"stat": "sum"}},
                                       gcar.normalize_options(None))
    with pytest.raises(gcar.CarrierError, match="the mean"):
        _arun(quant_sum)


def test_real_non_carriers_equal_the_graph_runs_not_a_carrier_rows(demo):
    """With spanning on and no margin, the non-carriers at the junction ± N on the path lacking the insertion are the
    rows the graph run labels -2 over the same target span (the read-level form of that rule)."""
    from services.graph_panel import analysis
    f = _het_insertion(demo)
    [non_path] = f["non_carrier_paths"]
    N = 200
    out = _payload(demo, f, spanning=True, margin=0, junction=N)
    mine = {r["aid"] for r in out["reads"] if r["path"] == non_path and r["status"] == "non-carrier"}

    async def go(reg):
        spec = analysis.parse(demo, reg, {"target": "grch38_chr3", "regions": [{"start": f["hi"] - N, "end": f["hi"] + N}],
                                          "observations": [{"id": "x", "dataset_id": "lifted", "kind": "graph",
                                                            "binding": non_path}]})
        sources, cells = analysis.needed_tiles(spec)
        tiles = await analysis.fetch_tiles(reg, spec["target"], sources, cells)
        regions, _plan = analysis.build_geometry(spec, tiles)
        return analysis._not_carrier_labels(demo, spec, regions, "x", {})
    labels = _arun(go)
    assert mine and set(labels) == mine



def test_a_read_hidden_by_min_footprints_contributes_no_evidence_or_count(tmp_path, monkeypatch):
    """Owner's rule (coordinator, 9 Dec): carriers use exactly the displayed reads. Through the real evaluate path
    (_native_rows -> AnalysisReadQuery with the request's filters, _native_events evidence looked up only for those
    rows) on a native BAM: two reads carry the same insertion; the one with 2 footprint calls is hidden by Min
    footprints 5 and appears in no count, read list or evidence; at 0 (as a request or Python min_footprints=0 asks)
    both count. Only the graph registration is stubbed (no graph package here)."""
    from array import array
    from types import SimpleNamespace
    import pysam
    from services.graph_panel import reads as greads
    from services.signal_evidence import min_footprints_for_request
    from state.browser_state import BrowserState
    path = str(tmp_path / "ins.bam")
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrQ", "LN": 20000}]}
    well = [("ns", array("I", [1 + 140 * k for k in range(8)])), ("nl", array("I", [120] * 8))]
    under = [("ns", array("I", [100, 700])), ("nl", array("I", [147, 147]))]
    with pysam.AlignmentFile(path, "wb", header=header) as out:
        for name, tags in (("called8", well), ("called2", under)):
            r = pysam.AlignedSegment(out.header)
            r.query_name, r.flag, r.reference_id, r.reference_start, r.mapping_quality = name, 0, 0, 4400, 60
            r.query_sequence = "ACGT" * 315
            r.cigarstring = "600M60I600M"
            for k, v in tags:
                r.set_tag(k, v)
            out.write(r)
    pysam.index(path)
    from models.domain import Dataset
    st = BrowserState(None)
    st.drop_short_terminal_footprints = False
    dataset = Dataset("nat", [path], "nat", data_type="bam")
    dataset.available_layers = {"footprint": True, "nuc": True}
    st.datasets["nat"] = dataset
    st.dataset_order.append("nat")
    j = 5000
    monkeypatch.setattr(greads, "read_bindings", lambda state, reg: [{"dataset_id": "nat", "kind": "native", "label": "nat",
                                                                       "paths": {"t": "chrQ"}}])
    reg = SimpleNamespace(binding=lambda target: {"path": {"contig": "chrQ"}})
    feat = {"target": "t", "hi": j, "bp": 60, "paths": {}}
    o = gcar.normalize_options({})

    def run(mf):
        with min_footprints_for_request(mf):
            return gcar.evaluate(st, reg, feat, ["nat"], o)

    shown = run(5)
    names = {r["id"] for r in shown["reads"]}
    assert names == {"called8"}, shown["reads"]
    assert sum(sum(ob["counts"].values()) for ob in shown["observations"]) == 1
    assert all(k[1] != "called2" for k in shown["rows"])
    every = run(0)
    assert {r["id"] for r in every["reads"]} == {"called8", "called2"}
    assert {r["id"]: r["status"] for r in every["reads"]}["called2"] == {r["id"]: r["status"] for r in every["reads"]}["called8"]
