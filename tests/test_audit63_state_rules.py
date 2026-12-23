"""Audit 63 (FB 3.2) State rules fixes: C-4 same-name reads of two libraries, C-5 SEQ-frame groups in the State BAM,
C-6 pooled BAM reference ids, C-7 precomputed states that a layer cannot carry, C-8 one evaluation mode for the table
and the hub, C-10 the layers' read policy, C-18 mixed-chromosome anchors, C-21 run requests, and the Python read
filters (Min footprints, spanning, signal filters, Hide read)."""
from __future__ import annotations

import json
from types import SimpleNamespace as N

import pytest

from browser_client import BrowserClient, HubRequestError
from services import state_rules as sr
from services import state_rules_runtime as rt
from test_state_rules_live import CHROM, _anchors, _rules, app  # noqa: F401

A = {"id": "a", "kind": "tss", "chrom": "c", "pos": 1000, "strand": "+", "label": "A", "gene": None}
TF = {"states": [{"id": "s", "targetLayers": ["tf"], "window": {"from": -10, "to": 10}}]}


def _state(rows_by_ds, declared=None):
    ws = {ds: N(start=0, reads=rows) for ds, rows in rows_by_ds.items()}
    return N(datasets={ds: N(path=ds, paths=[ds], data_type="bam") for ds in rows_by_ds},
             dataset_order=list(rows_by_ds), build_working_set=lambda ds, *a, **k: ws[ds])


# ------------------------------------------------------------------------------------------------ C-4

@pytest.mark.parametrize("order", [0, 1])
def test_c4_records_sharing_a_name_fold_as_the_hub_folds_them(order, monkeypatch):
    """Two libraries' reads named r: whatever order the working set lists them, the table counts the molecule as the
    hub does (provider_states.record_states): a state both give is its state; a disagreement is not evaluated."""
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: set())
    pos = dict(id="r", library_id="L1", intervals=[[0, 2000, 0]], layers={"tf": [[995, 1005]]})
    neg = dict(id="r", library_id="L2", intervals=[[0, 2000, 0]], layers={"tf": []})
    rows = [pos, neg] if order == 0 else [neg, pos]
    st = _state({"D": rows})
    out = rt.label(st, rules=TF, anchors=[A], layers=False)
    row = next(r for r in out["table"] if r["state"] == "s")
    assert (row["k"], row["n"]) == (0, 0)
    hit = dict(start=990, end=1010, datasets=["D"], stateSpec=dict(rules=TF, anchor=A, state="s", mode="rules"))
    assert rt.hub_states(st, hit)[0] == {("D", "r"): "."}
    # Agreeing records (two libraries, or a split read's pieces): one molecule in the state.
    out = rt.label(_state({"D": [pos, dict(pos, library_id="L2")]}), rules=TF, anchors=[A], layers=False)
    row = next(r for r in out["table"] if r["state"] == "s")
    assert (row["k"], row["n"]) == (1, 1)


def test_c4_engine_reads_keep_their_names(monkeypatch):
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: set())
    rows = [dict(id="r", library_id=lib, intervals=[[0, 2000, 0]], layers={"tf": [[995, 1005]]}) for lib in ("L1", "L2")]
    inp = rt.build_input(_state({"D": rows}), rules=TF, anchors=[A])
    assert [r["id"] for r in inp["reads"]] == ["r", "r"] and "names" not in inp
    rows = sr.label_reads(inp, sr.normalize_rule_set(TF))
    assert [(r["read"], r["states"]["s"]) for r in rows] == [("r", "1")]


def test_c4_bam_spanning_membership_is_per_record():
    rec = lambda s, e: N(query_name="r", reference_start=s, reference_end=e)  # noqa: E731
    spanning = {("L", "r", 100, 900)}
    assert rt.spanning_has_record(spanning, "L", rec(100, 900))
    assert not rt.spanning_has_record(spanning, "L", rec(400, 600))   # same name, same library, not spanning


# ------------------------------------------------------------------------------------------------ hidden reads

def test_hide_read_leaves_reads_out_of_the_input(monkeypatch):
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: set())
    rows = [dict(id=f"r{i}", intervals=[[0, 2000, 0]], layers={"tf": [[995, 1005]]}) for i in range(3)]
    rows.append(dict(id="r1_2", intervals=[[0, 2000, 0]], layers={"tf": [[995, 1005]]}))   # a segment of r1
    inp = rt.build_input(_state({"D": rows}), rules=TF, anchors=[A], hidden_reads={"D": ["r1"]})
    assert sorted(r["id"] for r in inp["reads"]) == ["r0", "r2"]   # as the read track hides them (segment suffix)


def test_keep_only_and_focus_leave_reads_out_of_the_input_before_the_cap(monkeypatch):
    """3.1.4 merge Codex #7: the panels' restriction (Keep only, a focused cluster: ``read_ids`` per dataset) leaves the
    other reads out before the cap, as the read track; a dataset not named keeps every read; a named segment admits
    its record's rows as the read track's named filter does; the BAM writer keeps the named records."""
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: set())
    rows = [dict(id=f"r{i}", intervals=[[0, 2000, 0]], layers={"tf": [[995, 1005]]}) for i in range(4)]
    rows.append(dict(id="r1_2", intervals=[[0, 2000, 0]], layers={"tf": [[995, 1005]]}))
    st = _state({"D": rows, "E": [dict(r) for r in rows]})
    inp = rt.build_input(st, rules=TF, anchors=[A], read_ids={"D": ["r0", "r1_2"]}, max_reads=2)
    by_ds = {}
    for r in inp["reads"]:
        by_ds.setdefault(r.get("dataset") or r.get("dataset_id"), []).append(r["id"])
    assert sorted(by_ds["D"]) == ["r0", "r1_2"]
    assert len(by_ds["E"]) == 2                       # unrestricted: the cap, over every read
    rec = lambda n: N(query_name=n)  # noqa: E731
    allowed = {"r0", "r1_2", "r1"}
    assert rt._record_allowed(rec("r1"), allowed) and rt._record_allowed(rec("r0"), allowed)
    assert not rt._record_allowed(rec("r2"), allowed)


def test_state_rule_routes_take_read_ids():
    import inspect
    from routers import state_rules as routes
    src = inspect.getsource(routes)
    assert src.count("read_ids=_read_ids(b)") == 3


# ------------------------------------------------------------------------------------------------ C-5

def test_c5_seq_frame_groups_are_not_mirrored_on_reverse_records():
    import pysam
    hdr = pysam.AlignmentHeader.from_dict({"SQ": [{"SN": "c", "LN": 5000}]})
    r = pysam.AlignedSegment(hdr)
    r.query_name, r.reference_id, r.reference_start, r.cigarstring, r.flag = "r", 0, 0, "1000M", 16
    r.query_sequence = "A" * 1000
    f = rt._mapper(r)
    assert f(90, 20, 1000, False) == (90, 110)       # a SEQ-frame "+" group of FiberHMM <= 2.12
    assert f(90, 20, 1000, True) == (890, 910)       # a molecular "." group
    assert f.recode(90, 20, 1000, False, True) == 890 and f.recode(890, 20, 1000, True, False) == 90


def test_c5_reverse_hard_clips_are_the_first_cigar_operation():
    """bam_tags.seq_span_to_molecular: a reverse 10H100M record (L 110), SEQ [20, 30) is molecular [70, 80)."""
    import pysam
    from services.bam_tags import seq_span_to_molecular
    hdr = pysam.AlignmentHeader.from_dict({"SQ": [{"SN": "c", "LN": 5000}]})
    r = pysam.AlignedSegment(hdr)
    r.query_name, r.reference_id, r.reference_start, r.cigarstring, r.flag = "r", 0, 0, "10H100M", 16
    r.query_sequence = "A" * 100
    f = rt._mapper(r)
    assert seq_span_to_molecular(20, 30, 110, 10, True) == [70, 80]
    assert f.recode(20, 10, 110, False, True) == 70 and f.recode(70, 10, 110, True, False) == 20
    assert f(70, 10, 110, True) == f(20, 10, 110, False) == (20, 30)


# ------------------------------------------------------------------------------------------------ C-6

def _bam(path, refs, name, ref, start, ma, *, flag=0, tag="MA", co=(), rg=None, sm=None):
    import pysam
    hdr = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": n, "LN": 10_000} for n in refs], "CO": list(co)}
    if rg:
        hdr["RG"] = [{"ID": rg, "SM": sm or rg}]
    with pysam.AlignmentFile(str(path), "wb", header=hdr) as out:
        r = pysam.AlignedSegment(out.header)
        r.query_name, r.reference_id, r.reference_start, r.cigarstring, r.flag = name, refs.index(ref), start, "1000M", flag
        r.query_sequence, r.mapping_quality = "A" * 1000, 60
        r.set_tag(tag, ma, "Z")
        if rg:
            r.set_tag("RG", rg, "Z")
        out.write(r)
    pysam.index(str(path))
    return str(path)


MA = "1000;nuc.:" + ",".join(f"{1 + 100 * i}-20" for i in range(8)) + ";"


def test_c6_pooled_state_bam_translates_reference_ids(tmp_path):
    import pysam
    a = _bam(tmp_path / "a.bam", ["chr1", "chr2"], "ra", "chr1", 100, MA)
    b = _bam(tmp_path / "b.bam", ["chr2", "chr1"], "rb", "chr1", 100, MA)
    rules = {"states": [{"id": "s", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}}]}
    anchor = {"chrom": "chr1", "pos": 500, "strand": "+"}
    rt.write_state_bam([a, b], str(tmp_path / "out.bam"), rules=rules, anchors=[anchor], chrom="chr1", start=0, end=2000)
    with pysam.AlignmentFile(str(tmp_path / "out.bam")) as bam:
        got = {r.query_name: r.reference_name for r in bam.fetch()}
    assert got == {"ra": "chr1", "rb": "chr1"}


def test_c6_pooled_bams_with_other_dictionaries_or_names_are_refused(tmp_path):
    a = _bam(tmp_path / "a.bam", ["chr1", "chr2"], "ra", "chr1", 100, MA)
    b = _bam(tmp_path / "b.bam", ["1", "2"], "rb", "1", 100, MA)
    rules = {"states": [{"id": "s", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}}]}
    with pytest.raises(rt.StateRulesError, match="name chr1 differently"):
        rt.write_state_bam([a, b], str(tmp_path / "out.bam"), rules=rules, anchors=[{"chrom": "chr1", "pos": 500}],
                           chrom="chr1", start=0, end=2000)


def test_c6_pooled_bams_in_other_ma_frames_are_refused(tmp_path):
    a = _bam(tmp_path / "a.bam", ["chr1"], "ra", "chr1", 100, MA, co=["FiberHMM coord=molecular"])
    b = _bam(tmp_path / "b.bam", ["chr1"], "rb", "chr1", 100, MA)
    rules = {"states": [{"id": "s", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}}]}
    with pytest.raises(rt.StateRulesError, match="different frames"):
        rt.write_state_bam([a, b], str(tmp_path / "out.bam"), rules=rules, anchors=[{"chrom": "chr1", "pos": 500}],
                           chrom="chr1", start=0, end=2000)


def test_c6_pooled_read_groups_are_kept(tmp_path):
    import pysam
    a = _bam(tmp_path / "a.bam", ["chr1"], "ra", "chr1", 100, MA, rg="A")
    b = _bam(tmp_path / "b.bam", ["chr1"], "rb", "chr1", 100, MA, rg="B")
    rules = {"states": [{"id": "s", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}}]}
    rt.write_state_bam([a, b], str(tmp_path / "out.bam"), rules=rules, anchors=[{"chrom": "chr1", "pos": 500}],
                       chrom="chr1", start=0, end=2000)
    with pysam.AlignmentFile(str(tmp_path / "out.bam")) as bam:
        assert {g["ID"] for g in bam.header.to_dict()["RG"]} == {"A", "B"}


def test_c5_a_reverse_ma_lowercase_record_is_read_and_written_molecular(tmp_path):
    """fibertools' Ma is molecular whatever the header says: a reverse record's state group lands where its call is."""
    import pysam
    # molecular [100, 120): reference [880, 900) on a reverse 1000M read at 0 (six calls: past Min footprints' 5)
    ma = "1000;nuc.:101-20,201-20,301-20,401-20,501-20,601-20;"
    src = _bam(tmp_path / "a.bam", ["chr1"], "ra", "chr1", 0, ma, flag=16, tag="Ma")
    rules = {"states": [{"id": "s", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}}]}
    out = rt.write_state_bam([src], str(tmp_path / "out.bam"), rules=rules, anchors=[{"chrom": "chr1", "pos": 890, "strand": "+"}],
                             chrom="chr1", start=0, end=2000)
    assert out["reads_with_layer"] == {"s": 1}
    with pysam.AlignmentFile(str(tmp_path / "out.bam")) as bam:
        r = next(bam.fetch())
        assert r.get_tag("XS") == "s" and r.get_tag("Ma").endswith(";st_s.:101-20")


# ------------------------------------------------------------------------------------------------ C-7

def test_c7_states_a_layer_cannot_carry_are_read_from_the_rules():
    two = sr.normalize_rule_set({"states": [{"id": "s", "targetLayers": ["tf"], "window": {"from": -50, "to": 50},
                                             "test": "centre", "minCalls": 2}]})
    anchors = [dict(A, id="a100", pos=100), dict(A, id="a150", pos=150)]
    read = {"dataset": "D", "id": "r", "start": 0, "end": 1000,
            "calls": {"tf": [[65, 75], [125, 135]], "st_s": [[65, 75], [125, 135]]}}
    inp = {"chrom": "c", "reads": [read], "anchors": anchors, "datasets": ["D"], "precomputed": {"D": {}}}
    pre, inp2, rules2 = rt.precomputed_evaluation(inp, two)
    assert pre
    states = {r["anchor"]: r["states"]["s"] for r in sr.label_reads(inp2, rules2)}
    assert states == {"a100": "1", "a150": "0"}   # as the rules say; the merged layer alone said 1 at a150
    assert rt.layerless_state(sr.normalize_rule_set({"states": [{"id": "d", "density": {"from": -100, "to": 100, "minPerKb": 0}}]})["states"][0])


def test_c7_state_layers_are_never_footprints_and_dependencies_hold_per_anchor():
    two = sr.normalize_rule_set({"states": [{"id": "s", "window": {"from": -50, "to": 50}, "test": "overlap", "minCalls": 2}]})
    read = {"dataset": "D", "id": "r", "start": 0, "end": 1000, "calls": {"tf": [[95, 105]], "st_other": [[110, 120]]}}
    states, _ = sr.evaluate_read(read, dict(A, pos=100), two)
    assert states["s"] == "0"            # one footprint; a state layer is not another
    deps = sr.normalize_rule_set({"states": [{"id": "p", "targetLayers": ["tf"], "window": {"from": -5, "to": 5}, "minCalls": 2},
                                             {"id": "s", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50},
                                              "dependsOn": {"state": "p", "value": "1"}, "dependencyMiss": "0"}]})
    pre = rt.precomputed_rules(deps, {})
    assert next(x for x in pre["states"] if x["id"] == "s")["dependsOn"] == {"state": "p", "value": "1"}


def test_signal_filters_are_named_as_documented_or_refused():
    c = BrowserClient.__new__(BrowserClient)
    assert c._signal_filter_dict(["hide_background"]) == {"hideBackground": True, "excludeUnscored": False,
                                                          "requireDetectable": False, "requireStructure": False}
    assert c._signal_filter_dict({"requireDetectable": True})["requireDetectable"] is True
    with pytest.raises(ValueError, match="Unknown signal filter"):
        c._signal_filter_dict({"hide_backgrounds": True})


def test_anchor_chromosome_spellings_are_one_chromosome(monkeypatch):
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: set())
    monkeypatch.setattr(rt, "_same_chrom", lambda a, b: str(a).replace("chr", "") == str(b).replace("chr", ""))
    rows = [dict(id="r", intervals=[[0, 3000, 0]], layers={"tf": [[995, 1005], [1995, 2005]]})]
    inp = rt.build_input(_state({"D": rows}), rules=TF, anchors=[dict(A, chrom="chr1"), dict(A, id="b", chrom="1", pos=2000)])
    assert {a["chrom"] for a in inp["anchors"]} == {"chr1"} and len(sr.label_reads(inp, sr.normalize_rule_set(TF))) == 2


# ------------------------------------------------------------------------------------------------ C-8

def test_c8_hub_states_use_the_tables_mode_for_every_dataset(monkeypatch):
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: {"st_s"} if paths == ["D"] else set())
    rows = {"D": [dict(id="r", intervals=[[0, 2000, 0]], layers={"st_s": [[999, 1001]]})],
            "E": [dict(id="r", intervals=[[0, 2000, 0]], layers={})]}
    st = _state(rows)
    table = rt.label(st, rules=TF, anchors=[A], layers=False)
    assert table["mode"] == "rules" and [(x["dataset"], x["k"]) for x in table["table"]] == [("D", 0), ("E", 0)]
    hit = dict(start=990, end=1010, datasets=["D", "E"], stateSpec=dict(rules=TF, anchor=A, state="s"))
    assert rt.hub_states(st, hit)[0] == {("D", "r"): "0", ("E", "r"): "0"}
    hit["stateSpec"]["mode"] = "rules"
    assert rt.hub_states(st, hit)[0][("D", "r")] == "0"


def test_c8_a_pooled_dataset_is_precomputed_only_when_every_file_declares(monkeypatch):
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: {"st_s"} if "one.bam" in paths else set())
    st = N(datasets={"P": N(paths=["one.bam", "two.bam"], data_type="bam")})
    assert rt.precomputed_layers(st, "P", sr.normalize_rule_set(TF)) == {}


# ------------------------------------------------------------------------------------------------ live: C-18, C-10, Python filters

def test_c18_anchors_on_several_chromosomes_are_refused(app, tmp_path):  # noqa: F811
    mixed = [{"chrom": CHROM, "pos": 47_516_000, "strand": "+"}, {"chrom": "chr1", "pos": 1000, "strand": "+"}]
    with pytest.raises(HubRequestError, match="several chromosomes"):
        app.quantify_states(_rules(), mixed)
    with pytest.raises(HubRequestError, match="several chromosomes"):
        app.write_state_bam(str(tmp_path / "x.bam"), _rules(), mixed)
    assert not (tmp_path / "x.bam").exists()


def test_python_state_rules_take_the_read_filters(app):  # noqa: F811
    n = lambda **kw: sum(r["n"] for r in app.quantify_states(_rules(), _anchors()[:1], **kw)["table"])  # noqa: E731
    at0, at20 = n(min_footprints=0), n(min_footprints=20)
    assert 0 < at20 < at0
    assert 0 < n(min_footprints=0, spanning=True, view=(47_515_300, 47_517_500)) < at0
    rows = app.get_read_states(_rules(), _anchors()[:1], min_footprints=0)
    one = rows[0]["read"]
    hidden = app.get_read_states(_rules(), _anchors()[:1], min_footprints=0, hidden_reads={"demo": [one]})
    assert one not in {r["read"] for r in hidden} and len(hidden) < len(rows)
    # 3.1.4 merge Codex #7: a panel's Keep only (read_ids) as the tab sends it.
    kept = app.get_read_states(_rules(), _anchors()[:1], min_footprints=0, read_ids={"demo": [one]})
    assert {r["read"] for r in kept} == {one}
    assert 0 < n(min_footprints=0, read_ids={"demo": [one]}) < at0
    with pytest.raises(ValueError):
        app.quantify_states(_rules(), _anchors()[:1], signal_filters={"hide_backgrounds": True})


def test_c10_state_layers_record_the_read_policy(app, tmp_path):  # noqa: F811
    import glob
    import os
    app.label_states(_rules(), _anchors()[:1], min_footprints=0)
    manifests = sorted(glob.glob(os.path.join(os.environ["FIBERBROWSER_STATE_RULES_DIR"], "run_*", "*.json")), key=os.path.getmtime)
    pol = json.loads(open(manifests[-1]).read())["provenance"]["read_policy"]
    assert pol["min_footprints"] == 0 and pol["hide_uncalled"] is True


# ------------------------------------------------------------------------------------------------ C-21

class _RunClient(BrowserClient):
    def __init__(self, answers):
        self.url, self.answers, self.sent = "http://x", list(answers), []

    def _post(self, path, body=None, **kw):
        self.sent.append((path, body))
        return {"success": True}

    def get_state_rules(self):
        req = self.sent[-1][1]["state_rules"]["run"]
        status, msg = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return {"run_request": {"id": req, "status": status, "message": msg}, "last_run": {"request": req} if status == "done" else None}


def test_c21_set_state_rules_waits_for_the_browsers_run():
    c = _RunClient([("pending", None), ("running", None), ("done", None)])
    out = c.set_state_rules(run=True, poll_interval=0)
    assert out["run_request"]["status"] == "done" and str(c.sent[-1][1]["state_rules"]["run"]).startswith("py-")
    with pytest.raises(RuntimeError, match="refused: State rules runs in the 3.2 hub"):
        _RunClient([("refused", "State rules runs in the 3.2 hub workspace")]).set_state_rules(run=True, poll_interval=0)
    with pytest.raises(RuntimeError, match="error: boom"):
        _RunClient([("error", "boom")]).set_state_rules(run=True, poll_interval=0)
    with pytest.raises(TimeoutError):
        _RunClient([("pending", None)]).set_state_rules(run=True, poll_interval=0, timeout=0.01)
    assert _RunClient([("pending", None)]).set_state_rules(run=True, wait=False)["run_request"].startswith("py-")


def test_c21_a_request_replaced_by_another_is_not_reported_as_done():
    class C(_RunClient):
        def get_state_rules(self):
            status = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            return {"run_request": {"id": status[0], "status": status[1]}, "last_run": {"request": status[0]}}
    c = C([])

    def run():
        mine = c.sent[-1][1]["state_rules"]["run"]
        c.answers = [(mine, "pending"), ("py-other", "done")]
    c._post = lambda path, body=None, **kw: (c.sent.append((path, body)), run(), {"success": True})[-1]
    with pytest.raises(RuntimeError, match="replaced by another"):
        c.set_state_rules(run=True, poll_interval=0)


# ------------------------------------------------------------------------------------------------ Codex o1

def test_o1_two_molecular_headers_pool_whatever_scan_groups_one_declares(tmp_path, monkeypatch):
    import pysam
    from services import bam_tags
    a = _bam(tmp_path / "a.bam", ["chr1"], "ra", "chr1", 100, MA, co=["FiberHMM coord=molecular"])
    b = _bam(tmp_path / "b.bam", ["chr1"], "rb", "chr1", 100, MA, co=["FiberHMM coord=molecular"])
    frames = iter([bam_tags.MAGroupFrame(True, True, frozenset({"scan_x"})), bam_tags.MAGroupFrame(True, False)])
    monkeypatch.setattr(bam_tags, "bam_ma_group_frame", lambda header: next(frames))
    rt._check_pooled_headers(pysam, [a, b], "chr1")       # not refused: both molecular in every group


def test_o1_each_state_group_is_written_in_its_own_output_frame(tmp_path, monkeypatch):
    import pysam
    from services import bam_tags
    # A SEQ-frame header (no coord=molecular, with evidence) where st_b alone is declared molecular: on a reverse record
    # st_a is written in SEQ frame and st_b mirrored into molecular frame.
    ma = "1000;nuc+:101-20,201-20,301-20,401-20,501-20,601-20;"
    src = _bam(tmp_path / "a.bam", ["chr1"], "ra", "chr1", 0, ma, flag=16)
    real = bam_tags.bam_ma_group_frame
    monkeypatch.setattr(rt, "bam_ma_group_frame", lambda h: bam_tags.MAGroupFrame(False, True, frozenset({"st_b"})), raising=False)
    monkeypatch.setattr(bam_tags, "bam_ma_group_frame", lambda h: bam_tags.MAGroupFrame(False, True, frozenset({"st_b"})))
    rules = {"states": [{"id": "a", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}},
                        {"id": "b", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}}]}
    rt.write_state_bam([src], str(tmp_path / "out.bam"), rules=rules, anchors=[{"chrom": "chr1", "pos": 110, "strand": "+"}],
                       chrom="chr1", start=0, end=2000)
    monkeypatch.setattr(bam_tags, "bam_ma_group_frame", real)
    with pysam.AlignmentFile(str(tmp_path / "out.bam")) as bam:
        tag = next(bam.fetch()).get_tag("MA")
    assert ";st_a.:101-20" in tag and ";st_b.:881-20" in tag, tag


def test_o1_hub_and_table_agree_on_a_bare_precomputed_layer_under_a_negated_any_layer_state(monkeypatch):
    rules = {"states": [{"id": "s", "targetLayers": ["tf"], "window": {"from": -10, "to": 10}},
                        {"id": "n", "targetLayers": [], "window": {"from": -10, "to": 10}, "negate": True}]}
    # The BAM carries state s under its bare name "s"; no footprint near the anchor.
    monkeypatch.setattr(rt, "precomputed_layers", lambda state, ds, rs: {"s": "s"})
    rows = {"D": [dict(id="r", intervals=[[0, 2000, 0]], layers={"s": [[999, 1001]]})]}
    st = _state(rows)
    table = rt.label(st, rules=rules, anchors=[A], layers=False)
    k_table = {x["state"]: x["k"] for x in table["table"]}
    hit = dict(start=990, end=1010, datasets=["D"], stateSpec=dict(rules=rules, anchor=A, state="n", mode=table["mode"]))
    hub = rt.hub_states(st, hit)[0]
    assert table["mode"] == "precomputed" and k_table["n"] == 1 and hub == {("D", "r"): "1"}


def test_o1_the_write_route_spans_every_anchor_whatever_its_chromosome_spelling(tmp_path, monkeypatch):
    import asyncio
    from routers import state_rules as route
    monkeypatch.setattr(rt, "_same_chrom", lambda a, b: str(a).replace("chr", "") == str(b).replace("chr", ""))
    seen = {}

    async def fake_write(fn, *args, **kw):
        seen.update(kw)
        return {}
    monkeypatch.setattr(route, "_write", fake_write)
    monkeypatch.setattr("services.lab.paths.confine", lambda *a, **k: None)
    st = N(datasets={"D": N(id="D", data_type="bam", paths=["d.bam"], path="d.bam")}, dataset_order=["D"])
    body = {"output": str(tmp_path / "o.bam"), "dataset_id": "D", "rules": TF,
            "anchors": [dict(A, chrom="chr1", pos=1000), dict(A, id="b", chrom="1", pos=5000)]}
    asyncio.run(route.state_rules_write_bam(body, state=st))
    assert seen["start"] <= 990 and seen["end"] >= 5010 and {a["chrom"] for a in seen["anchors"]} == {"chr1"}


def test_o1_one_read_group_id_with_two_samples_is_refused(tmp_path):
    a = _bam(tmp_path / "a.bam", ["chr1"], "ra", "chr1", 100, MA, rg="G", sm="s1")
    b = _bam(tmp_path / "b.bam", ["chr1"], "rb", "chr1", 100, MA, rg="G", sm="s2")
    with pytest.raises(rt.StateRulesError, match="read group G differently"):
        rt.write_state_bam([a, b], str(tmp_path / "out.bam"), rules={"states": [{"id": "s", "targetLayers": ["nuc"], "window": {"from": -50, "to": 50}}]},
                           anchors=[{"chrom": "chr1", "pos": 500}], chrom="chr1", start=0, end=2000)


def test_o1_a_request_replaced_before_the_browser_saw_it_raises_not_times_out():
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.get_state_rules = lambda: {"run_request": {"id": "py-b", "status": "running"}, "replaced_requests": ["py-a"],
                                 "last_run": None}
    with pytest.raises(RuntimeError, match="replaced"):
        c._wait_state_run("py-a", timeout=5, poll_interval=0.01)


def test_e1_a_selected_negated_state_reads_as_the_table_did(monkeypatch):
    rules = {"states": [{"id": "s", "targetLayers": ["tf"], "window": {"from": -10, "to": 10}},
                        {"id": "n", "targetLayers": [], "window": {"from": -10, "to": 10}, "negate": True}]}
    monkeypatch.setattr(rt, "declared_ma_layers", lambda paths: {"s"})
    rows = {"D": [dict(id="r", intervals=[[0, 2000, 0]], layers={"s": [[999, 1001]]})]}
    st = _state(rows)
    table = rt.label(st, rules=rules, anchors=[A], layers=False)
    assert table["mode"] == "precomputed" and {x["state"]: x["k"] for x in table["table"]}["n"] == 1
    # The hit as the browser makes it: the closure of n (n alone) and the run's own query.
    closure = {"states": [rules["states"][1]]}
    hit = dict(start=990, end=1010, datasets=["D"], stateSpec=dict(rules=closure, anchor=A, state="n", mode="precomputed",
                                                                    run=dict(start=table["region"]["start"], end=table["region"]["end"],
                                                                             datasets=["D"], rules=rules)))
    assert rt.hub_states(st, hit)[0] == {("D", "r"): "1"}


def test_e1_negative_max_reads_keeps_every_read_and_reports_no_truncation():
    rows = {"D": [dict(id="r", intervals=[[0, 2000, 0]], layers={"tf": [[995, 1005]]})]}
    inp = rt.build_input(_state(rows), rules=TF, anchors=[A], max_reads=-1)
    assert len(inp["reads"]) == 1 and inp["truncated"] == {}


def test_e1_python_waits_ignore_an_empty_snapshot_and_reject_late_answers():
    import time as _t
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    snaps = iter([{}, {"run_request": {"id": "py-x", "status": "done"}, "last_run": {"request": "py-x"}}])
    c.get_state_rules = lambda: next(snaps)
    assert c._wait_state_run("py-x", timeout=5, poll_interval=0.01)["run_request"]["id"] == "py-x"

    def slow():
        _t.sleep(0.1)
        return {"run_request": {"id": "py-y", "status": "done"}, "last_run": {"request": "py-y"}}
    c.get_state_rules = slow
    with pytest.raises(TimeoutError):
        c._wait_state_run("py-y", timeout=0.05, poll_interval=0.01)


def test_e2_a_zero_read_cap_over_http_keeps_every_read(monkeypatch):
    import asyncio
    from routers import state_rules as route
    seen = {}
    monkeypatch.setattr(rt, "build_input", lambda state, **kw: seen.update(kw) or {})
    asyncio.run(route.state_rules_input({"rules": TF, "anchors": [A], "max_reads": 0}, state=N()))
    assert seen["max_reads"] == 0
    asyncio.run(route.state_rules_input({"rules": TF, "anchors": [A]}, state=N()))
    assert seen["max_reads"] == rt.MAX_READS_DEFAULT


def test_e2_a_finished_run_whose_slot_a_later_request_took_returns():
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.get_state_rules = lambda: {"run_request": {"id": "py-b", "status": "error"}, "replaced_requests": [],
                                 "last_run": {"request": "py-a"}}
    assert c._wait_state_run("py-a", timeout=1, poll_interval=0.01)["last_run"]["request"] == "py-a"


def test_e3_a_replaced_run_whose_table_was_shown_still_reads_as_replaced():
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.get_state_rules = lambda: {"run_request": {"id": "py-b", "status": "running"}, "replaced_requests": ["py-a"],
                                 "last_run": {"request": "py-a"}}
    with pytest.raises(RuntimeError, match="replaced"):
        c._wait_state_run("py-a", timeout=1, poll_interval=0.01)


def test_e3_an_expired_wait_never_polls_again():
    import time as _t
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    polls = []

    def snap():
        polls.append(1)
        _t.sleep(0.05)
        return {"run_request": {"id": "py-z", "status": "running"}, "replaced_requests": [], "last_run": None}
    c.get_state_rules = snap
    with pytest.raises(TimeoutError):
        c._wait_state_run("py-z", timeout=0.02, poll_interval=1)
    assert len(polls) == 1
