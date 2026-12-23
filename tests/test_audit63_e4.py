"""Audit 63 e4 (FB 3.2 State rules): a call cut by the region is read whole through its record's alignment (an
insertion inside the call keeps its reference span), also at both edges and for primary footprints; duplicate anchor
ids are one anchor everywhere (input, writer); a dataset with no read in a feature's reach is still listed (its panel
filters to nothing); the notebook's wait reads each request's own outcome."""
from __future__ import annotations

from types import SimpleNamespace as N

import pytest

from services import state_rules as sr
from services import state_rules_runtime as rt

A1 = {"id": "a1", "kind": "site", "chrom": "c", "pos": 1000, "strand": ".", "label": "a1"}
A2 = {"id": "a2", "kind": "site", "chrom": "c", "pos": 5000, "strand": ".", "label": "a2"}


def _bam_with_insertion(tmp_path):
    """One record at 770, CIGAR 200M30I200M, with a 130-base tf call (query 200..330) that starts inside the
    insertion: its reference span is [970, 1070), its molecular length 130."""
    import pysam
    fa = tmp_path / "ref.fa"
    fa.write_text(">c\n" + "\n".join("ACGT" * 20 for _ in range(125)) + "\n")
    pysam.faidx(str(fa))
    hdr = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "c", "LN": 10_000}],
           "CO": ["MA-TYPES tf:footprint"]}
    path = tmp_path / "ins.bam"
    with pysam.AlignmentFile(str(path), "wb", header=hdr) as out:
        r = pysam.AlignedSegment(out.header)
        r.query_name, r.reference_id, r.reference_start, r.cigarstring, r.flag = "ins", 0, 770, "200M30I200M", 0
        r.query_sequence, r.mapping_quality = "A" * 430, 60
        r.set_tag("MA", "430;tf.:201-130;", "Z")
        out.write(r)
    pysam.index(str(path))
    return str(fa), str(path)


def _real_state(tmp_path):
    from state.browser_state import BrowserState
    fa, bam = _bam_with_insertion(tmp_path)
    state = BrowserState(None, None, None, None)
    assert state._load_fasta(fa) is None
    ds = state.add_dataset("ins", bam, label="ins")
    return state, ds.id


def test_e4_a_call_with_an_insertion_is_read_at_its_mapped_span_whatever_the_region(tmp_path):
    state, ds = _real_state(tmp_path)
    wide = rt.build_input(state, rules=sr.normalize_rule_set({"states": []}), anchors=[A1], dataset_ids=[ds],
                          start=600, end=1400, max_reads=-1)
    calls = {tuple(c) for r in wide["reads"] for c in r["calls"].get("tf", [])}
    assert calls == {(970, 1070)}, calls                       # the alignment's span (the parent read it so)
    cut = rt.build_input(state, rules=sr.normalize_rule_set({"states": []}), anchors=[A1], dataset_ids=[ds],
                         start=930, end=1070, max_reads=-1)
    assert {tuple(c) for r in cut["reads"] for c in r["calls"].get("tf", [])} == {(970, 1070)}   # never [970, 1100)
    cut_left = rt.build_input(state, rules=sr.normalize_rule_set({"states": []}), anchors=[A1], dataset_ids=[ds],
                              start=1000, end=1200, max_reads=-1)
    assert {tuple(c) for r in cut_left["reads"] for c in r["calls"].get("tf", [])} == {(970, 1070)}


def test_e4_a_size_minimum_never_passes_on_an_invented_span(tmp_path):
    state, ds = _real_state(tmp_path)
    rules = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 120,
                                               "sizeMax": 500, "window": {"from": -20, "to": 20}}]})
    anchor = dict(A1, pos=1040)
    one = rt.label(state, rules=rules, anchors=[anchor], dataset_ids=[ds], start=930, end=1070, layers=False)
    two = rt.label(state, rules=rules, anchors=[anchor, dict(A2, pos=1300)], dataset_ids=[ds], layers=False)
    k1 = {r["anchor"]: (r["k"], r["n"]) for r in one["table"]}
    k2 = {r["anchor"]: (r["k"], r["n"]) for r in two["table"]}
    assert k1["a1"] == k2["a1"] == (0, 1)


def _clipping(records, primary=False):
    """A working set that clips every call to its region (keeping the molecular length third), as working_sets."""
    class St:
        datasets = {"d": N()}
        dataset_order = ["d"]

        def build_working_set(self, ds, chrom, start, end, **kw):
            got = []
            for r in records:
                if not (r["reference_start"] < end and r["reference_end"] > start):
                    continue
                ivs = [[max(a, start) - start, min(b, end) - start, b - a] for a, b in r["_tf"] if b > start and a < end]
                src = [[a - start, b - start, b - a] for a, b in r["_tf"] if b > start and a < end]   # the loader's
                row = dict(r, layers={} if primary else {"tf": {"intervals": ivs, "source_intervals": src}})
                if primary:
                    row["intervals"], row["source_intervals"] = ivs, src
                got.append(row)
            return N(start=start, reads=got)
    return St()


@pytest.mark.parametrize("primary", [False, True])
def test_e4_a_call_cut_at_both_edges_is_read_whole_whatever_anchors_the_run_has(primary):
    layer = "footprint" if primary else "tf"
    rules = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": [layer], "sizeMin": 180,
                                               "sizeMax": 500, "window": {"from": -20, "to": 20}}]})
    st = _clipping([{"id": "r", "analysis_id": "r", "reference_start": 700, "reference_end": 1300, "_tf": [[900, 1100]]}],
                   primary)
    one = rt.label(st, rules=rules, anchors=[A1], dataset_ids=["d"], start=930, end=1070, layers=False)
    two = rt.label(st, rules=rules, anchors=[A1, A2], dataset_ids=["d"], layers=False)
    k1 = {r["anchor"]: (r["k"], r["n"]) for r in one["table"]}
    k2 = {r["anchor"]: (r["k"], r["n"]) for r in two["table"]}
    assert k1["a1"] == k2["a1"] == (1, 1)


def test_e4_whole_calls_never_change_which_reads_are_read():
    st = _clipping([{"id": "r", "analysis_id": "r", "reference_start": 700, "reference_end": 1300, "_tf": [[900, 1100]]},
                    {"id": "far", "analysis_id": "far", "reference_start": 1200, "reference_end": 1500, "_tf": [[1250, 1300]]}])
    inp = rt.build_input(st, rules=sr.normalize_rule_set({"states": []}), anchors=[A1], dataset_ids=["d"],
                         start=930, end=1070)
    assert [r["id"] for r in inp["reads"]] == ["r"]


# ------------------------------------------------------------------------------------------------ duplicate anchors

def test_e4_duplicate_anchor_ids_are_one_anchor_in_the_input():
    st = _clipping([{"id": "r", "analysis_id": "r", "reference_start": 700, "reference_end": 1300, "_tf": [[990, 1010]]}])
    inp = rt.build_input(st, rules=sr.normalize_rule_set({"states": []}), anchors=[A1, dict(A1, pos=1200), A1],
                         dataset_ids=["d"], start=700, end=1300)
    assert [(a["id"], a["pos"]) for a in inp["anchors"]] == [("a1", 1000)]


def test_e4_the_state_bam_reads_a_duplicated_anchor_id_at_its_first_position_as_the_table(tmp_path):
    import pysam
    from test_audit63_state_rules import _bam
    ma = "1000;nuc.:" + ",".join(f"{1 + 100 * i}-20" for i in range(1, 7)) + ";"     # calls at 100..120 .. 600..620
    src = _bam(tmp_path / "s.bam", ["c"], "r", "c", 0, ma)
    rules = sr.normalize_rule_set({"states": [{"id": "s", "label": "S", "targetLayers": ["nuc"],
                                               "window": {"from": -20, "to": 20}}]})
    dup = [dict(A1, pos=700), dict(A1, pos=610)]          # one id, two positions: the first (no call) is the anchor
    out = tmp_path / "o.bam"
    rt.write_state_bam([src], str(out), rules=rules, anchors=dup, chrom="c", start=0, end=2000)
    with pysam.AlignmentFile(str(out), "rb") as f:
        xs = [rec.get_tag("XS") for rec in f]
    assert xs == ["none"]
    one = rt.write_state_bam([src], str(tmp_path / "p.bam"), rules=rules, anchors=[dict(A1, pos=610)], chrom="c",
                             start=0, end=2000)
    with pysam.AlignmentFile(str(tmp_path / "p.bam"), "rb") as f:
        assert [rec.get_tag("XS") for rec in f] == ["s"], one     # the test sees a call where there is one


# ------------------------------------------------------------------------------------------------ padding-only datasets

def test_e4_a_dataset_with_no_read_in_the_reach_is_listed_and_filters_to_nothing(monkeypatch):
    from services import feature_states as fs

    def provider(state, source, f):
        return {("X", "x1"): "1"}, ["X", "Y"], "S", (950, 1050)
    monkeypatch.setattr(fs, "_provider", lambda kind, source: (provider, False))
    monkeypatch.setattr(fs, "_clean", lambda features: features)
    got = fs.feature_states(N(), [{"kind": "hub", "source": "hub:x", "id": "s"}])
    assert got["by_dataset"] == {"X": {"x1": "1"}, "Y": {}}


# ------------------------------------------------------------------------------------------------ notebook outcomes

class _Snap:
    def __init__(self, snaps):
        self.snaps = list(snaps)

    def __call__(self):
        return self.snaps.pop(0) if len(self.snaps) > 1 else self.snaps[0]


def _client(snaps):
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.get_state_rules = _Snap(snaps)
    return c


def test_e4_a_run_that_failed_then_lost_the_slot_is_a_failure_not_a_success():
    snap = {"run_request": {"id": "B", "status": "pending"}, "last_run": {"request": "A"}, "replaced_requests": [],
            "request_outcomes": [{"id": "A", "status": "error", "message": "label failed"}]}
    with pytest.raises(RuntimeError, match="label failed"):
        _client([snap])._wait_state_run("A", timeout=1, poll_interval=0.01)


def test_e4_a_run_replaced_by_a_restored_session_reads_back_replaced():
    snap = {"run_request": {"id": "A", "status": "error", "message": "Replaced: a restored session"},
            "last_run": None, "replaced_requests": ["A"],
            "request_outcomes": [{"id": "A", "status": "replaced", "message": "Replaced: a restored session"}]}
    with pytest.raises(RuntimeError, match="replaced"):
        _client([snap])._wait_state_run("A", timeout=1, poll_interval=0.01)


def test_e4_a_run_done_whose_slot_a_later_request_took_returns():
    snap = {"run_request": {"id": "B", "status": "running"}, "last_run": {"request": "A"}, "replaced_requests": [],
            "request_outcomes": [{"id": "A", "status": "done", "message": None}]}
    assert _client([snap])._wait_state_run("A", timeout=1, poll_interval=0.01) is snap


def test_e4_without_an_outcome_a_shown_table_is_not_yet_success():
    pending = {"run_request": {"id": "B", "status": "pending"}, "last_run": {"request": "A"}, "replaced_requests": [],
               "request_outcomes": []}
    with pytest.raises(TimeoutError):
        _client([pending])._wait_state_run("A", timeout=0.05, poll_interval=0.01)


# ------------------------------------------------------------------------------------------------ genome tokens (LOW)

def test_e4_status_and_cancel_refuse_a_repeated_token():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import genome
    app = FastAPI()
    app.include_router(genome.router)
    client = TestClient(app)
    assert client.get("/api/genome/download_progress?genome_id=dm6&token=&token=b").status_code == 400
    assert client.post("/api/genome/download_cancel?genome_id=dm6&token=a&token=b").status_code == 400
    assert client.get("/api/genome/download_progress?genome_id=dm6&token=b").status_code == 200


# ------------------------------------------------------------------------------------------------ e5

def _clipping_multi(records):
    """As _clipping, with several calls per record and the record's own library (rows sharing a name stay apart)."""
    class St:
        datasets = {"d": N()}
        dataset_order = ["d"]
        asked = []

        def build_working_set(self, ds, chrom, start, end, **kw):
            St.asked.append((start, end, kw.get("read_ids")))
            got = []
            for r in records:
                if not (r["reference_start"] < end and r["reference_end"] > start):
                    continue
                ivs = [[max(c[0], start) - start, min(c[1], end) - start, c[2] if len(c) > 2 else c[1] - c[0]]
                       for c in r["_tf"] if c[1] > start and c[0] < end]
                src = [[c[0] - start, c[1] - start, c[2] if len(c) > 2 else c[1] - c[0]]
                       for c in r["_tf"] if c[1] > start and c[0] < end]
                got.append(dict(r, layers={"tf": {"intervals": ivs, "source_intervals": src}}))
            return N(start=start, reads=got)
    return St()


@pytest.mark.parametrize("order", [0, 1])
def test_e5_same_name_records_keep_their_own_calls(order):
    big = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 120,
                                             "sizeMax": 500, "window": {"from": -20, "to": 20}}]})
    a = {"id": "r", "analysis_id": "r", "library_id": "L1", "reference_start": 700, "reference_end": 1300, "_tf": [[810, 1005]]}
    b = {"id": "r", "analysis_id": "r", "library_id": "L2", "reference_start": 800, "reference_end": 1300, "_tf": [[920, 1005]]}
    st = _clipping_multi([a, b] if order == 0 else [b, a])
    one = rt.label(st, rules=big, anchors=[dict(A1, pos=990)], dataset_ids=["d"], start=930, end=1070, layers=False)
    two = rt.label(st, rules=big, anchors=[dict(A1, pos=990), A2], dataset_ids=["d"], layers=False)
    for t in (one, two):
        row = next(r for r in t["table"] if r["anchor"] == "a1")
        assert (row["k"], row["n"]) == (0, 0)          # the records disagree: the molecule is not evaluated


def test_e5_two_calls_clipped_to_one_span_stay_two_calls():
    two_calls = sr.normalize_rule_set({"states": [{"id": "pair", "label": "P", "targetLayers": ["tf"], "minCalls": 2,
                                                   "window": {"from": -60, "to": 20}}]})
    st = _clipping_multi([{"id": "r", "analysis_id": "r", "reference_start": 700, "reference_end": 1300,
                           "_tf": [[810, 1005], [920, 1005]]}])
    one = rt.label(st, rules=two_calls, anchors=[dict(A1, pos=990)], dataset_ids=["d"], start=930, end=1070, layers=False)
    two = rt.label(st, rules=two_calls, anchors=[dict(A1, pos=990), A2], dataset_ids=["d"], layers=False)
    k = [next((r["k"], r["n"]) for r in t["table"] if r["anchor"] == "a1") for t in (one, two)]
    assert k[0] == k[1] == (1, 1)


def test_e5_a_call_spanning_a_long_deletion_is_read_whole():
    huge = sr.normalize_rule_set({"states": [{"id": "h", "label": "H", "targetLayers": ["tf"], "sizeMin": 5,
                                              "sizeMax": 70_000, "window": {"from": -20, "to": 20}}]})
    st = _clipping_multi([{"id": "r", "analysis_id": "r", "reference_start": 650, "reference_end": 101_450,
                           "_tf": [[950, 101_050, 100]]}])   # 100 bases over a 100 kb deletion
    inp = rt.build_input(st, rules=huge, anchors=[A1], dataset_ids=["d"], start=930, end=1070)
    assert inp["reads"][0]["calls"]["tf"] == [[950, 101_050]]
    t = rt.label(st, rules=huge, anchors=[A1], dataset_ids=["d"], start=930, end=1070, layers=False)
    assert [(r["k"], r["n"]) for r in t["table"]] == [(0, 1)]       # 100,100 bp is over sizeMax


def test_e8_a_call_longer_than_a_labelling_is_still_read_whole():
    st = _clipping_multi([{"id": "r", "analysis_id": "r", "reference_start": 0, "reference_end": 9_000_000,
                           "_tf": [[950, 5_000_000]]},
                          {"id": "s", "analysis_id": "s", "reference_start": 900, "reference_end": 1100, "_tf": [[990, 1010]]}])
    inp = rt.build_input(st, rules=sr.normalize_rule_set({"states": []}), anchors=[A1], dataset_ids=["d"],
                         start=930, end=1070)
    assert [r["id"] for r in inp["reads"]] == ["r", "s"] and not inp.get("clipped")
    assert inp["reads"][0]["calls"]["tf"] == [[950, 5_000_000]]


def test_e5_a_hit_without_its_run_reads_cut_calls_whole_too():
    big = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 120,
                                             "sizeMax": 500, "window": {"from": -20, "to": 20}}]})
    st = _clipping_multi([{"id": "r", "analysis_id": "r", "reference_start": 700, "reference_end": 1300, "_tf": [[810, 1005]]}])
    hit = {"stateSpec": {"rules": big, "anchor": dict(A1, pos=990), "state": "big", "mode": "rules"},
           "datasets": ["d"], "start": 990, "end": 991}
    states, *_ = rt.hub_states(st, hit)
    assert states == {("d", "r"): "1"}


def test_e5_a_duplicated_anchor_id_never_widens_the_export(tmp_path, monkeypatch):
    import asyncio
    from routers import state_rules as route
    seen = {}

    async def fake_write(fn, *args, **kw):
        seen.update(kw)
        return {}
    monkeypatch.setattr(route, "_write", fake_write)
    monkeypatch.setattr("services.lab.paths.confine", lambda *a, **k: None)
    st = N(datasets={"D": N(id="D", data_type="bam", paths=["d.bam"], path="d.bam")}, dataset_order=["D"])
    rules = {"states": [{"id": "s", "targetLayers": ["tf"], "window": {"from": -10, "to": 10}}]}
    body = {"output": str(tmp_path / "o.bam"), "dataset_id": "D", "rules": rules,
            "anchors": [dict(A1, chrom="c", pos=1000), dict(A1, chrom="c", pos=5000)]}
    asyncio.run(route.state_rules_write_bam(body, state=st))
    assert seen["end"] < 2000 and [a["pos"] for a in seen["anchors"]] == [1000]


def test_e5_a_duplicated_anchor_id_on_another_chromosome_is_refused_by_the_input_as_by_the_export():
    st = _clipping_multi([])
    with pytest.raises(rt.StateRulesError, match="several chromosomes"):
        rt.build_input(st, rules=sr.normalize_rule_set({"states": []}), anchors=[A1, dict(A1, chrom="x")],
                       dataset_ids=["d"])


# ------------------------------------------------------------------------------------------------ e6

class _Packed:
    """A working set's reads rebuilt as new dicts on every pass (as PackedReads iterates)."""
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return (dict(r) for r in self.rows)

    def __len__(self):
        return len(self.rows)

    def __bool__(self):
        return bool(self.rows)


def _state_of(fn):
    class St:
        datasets = {"d": N()}
        dataset_order = ["d"]

        def build_working_set(self, ds, chrom, start, end, **kw):
            return fn(start, end, kw)
    return St()


def _clip(rows, start, end, sources=True):
    """As the loader under State rules' unclipped working set: clipped calls with their whole spans (``sources``
    False: a source that keeps none)."""
    out = []
    for r in rows:
        if not (r["reference_start"] < end and r["reference_end"] > start):
            continue
        keep = [c for c in r["_tf"] if c[1] > start and c[0] < end]
        layer = {"intervals": [[max(c[0], start) - start, min(c[1], end) - start, c[2] if len(c) > 2 else c[1] - c[0]]
                               for c in keep]}
        if sources and not r.get("_no_sources"):
            layer["source_intervals"] = [[c[0] - start, c[1] - start, c[2] if len(c) > 2 else c[1] - c[0]] for c in keep]
        out.append(dict(r, layers={"tf": layer}))
    return out


BIG = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 120,
                                         "sizeMax": 10_000_000, "window": {"from": -20, "to": 20}}]})


def test_e8_a_packed_working_set_reads_whole_calls():
    rows = [{"id": "huge", "analysis_id": "huge", "reference_start": 0, "reference_end": 9_000_000, "_tf": [[950, 5_000_000]]},
            {"id": "ok", "analysis_id": "ok", "reference_start": 700, "reference_end": 1300, "_tf": [[800, 1005]]}]
    st = _state_of(lambda s, e, kw: N(start=s, reads=_Packed(_clip(rows, s, e))))
    t = rt.label(st, rules=BIG, anchors=[dict(A1, pos=990)], dataset_ids=["d"], start=930, end=1070, layers=False)
    assert [(r["k"], r["n"]) for r in t["table"]] == [(1, 2)] and not t["clipped"]   # both evaluated, whole


def test_e8_a_read_whose_source_keeps_no_whole_span_is_evaluated_cut_and_counted_never_left_out():
    rows = [{"id": "plain", "analysis_id": "plain", "reference_start": 700, "reference_end": 1300, "_tf": [[800, 1005]],
             "_no_sources": True},
            {"id": "ok", "analysis_id": "ok", "reference_start": 700, "reference_end": 1300, "_tf": [[800, 1005]]}]
    st = _state_of(lambda s, e, kw: N(start=s, reads=_clip(rows, s, e)))
    inp = rt.build_input(st, rules=BIG, anchors=[dict(A1, pos=990)], dataset_ids=["d"], start=930, end=1070)
    assert {r["id"]: r["calls"]["tf"] for r in inp["reads"]} == {"plain": [[930, 1005]], "ok": [[800, 1005]]}
    assert inp["clipped"] == {"d": 1}
    t = rt.label(st, rules=BIG, anchors=[dict(A1, pos=990)], dataset_ids=["d"], start=930, end=1070, layers=False)
    assert t["clipped"] == {"d": 1} and [(r["k"], r["n"]) for r in t["table"]] == [(1, 2)]


def test_e8_an_uncut_call_without_a_whole_span_is_not_counted_clipped():
    rows = [{"id": "plain", "analysis_id": "plain", "reference_start": 700, "reference_end": 1300, "_tf": [[980, 1005]],
             "_no_sources": True}]
    st = _state_of(lambda s, e, kw: N(start=s, reads=_clip(rows, s, e)))
    inp = rt.build_input(st, rules=BIG, anchors=[dict(A1, pos=990)], dataset_ids=["d"], start=930, end=1070)
    assert not inp.get("clipped")


def test_e6_a_piece_outside_the_reach_never_turns_a_fallback_hit_dot():
    piece_far = {"id": "m", "analysis_id": "m", "reference_start": 0, "reference_end": 960, "_tf": [[100, 3_000_000]]}
    piece_ok = {"id": "m", "analysis_id": "m", "reference_start": 975, "reference_end": 1300, "_tf": [[985, 1105]]}
    st = _state_of(lambda s, e, kw: N(start=s, reads=_clip([piece_far, piece_ok], s, e)))
    rules = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 100,
                                               "window": {"from": -10, "to": 30}}]})
    hit = {"stateSpec": {"rules": rules, "anchor": dict(A1, pos=990), "state": "big", "mode": "rules"},
           "datasets": ["d"], "start": 990, "end": 991}
    states, *_ = rt.hub_states(st, hit)
    assert states == {("d", "m"): "1"}


def test_e6_reading_whole_calls_is_linear_in_the_calls():
    import time
    calls = [[700 + 5 * i, 702 + 5 * i] for i in range(20_000)] + [[100_690, 100_800]]
    rec = {"id": "r", "analysis_id": "r", "reference_start": 0, "reference_end": 200_000, "_tf": calls}
    st = _state_of(lambda s, e, kw: N(start=s, reads=_clip([rec], s, e)))
    t0 = time.perf_counter()
    inp = rt.build_input(st, rules=BIG, anchors=[dict(A1, pos=50_000)], dataset_ids=["d"], start=600, end=100_700)
    assert time.perf_counter() - t0 < 1.5
    assert inp["reads"][0]["calls"]["tf"][-1] == [100_690, 100_800]


def test_e6_a_refused_request_reads_back_refused_from_its_outcome():
    snap = {"run_request": {"id": "B", "status": "refused", "message": "classic hub"}, "last_run": None,
            "replaced_requests": [], "request_outcomes": [{"id": "A", "status": "refused", "message": "classic hub"}]}
    with pytest.raises(RuntimeError, match="refused"):
        _client([snap])._wait_state_run("A", timeout=1, poll_interval=0.01)


