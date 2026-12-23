"""Audit 63 o1: the Python twin folds per anchor, joins joint states by molecule, and is order-invariant; the hub's
states for a hit equal the table's at that anchor when one molecule has records at two anchors."""
from __future__ import annotations

from services import state_rules as sr

RULES = sr.normalize_rule_set({"states": [{"id": "bound", "label": "Bound", "targetLayers": ["tf"], "sizeMin": 5,
                                            "sizeMax": 60, "window": {"from": -50, "to": 50}}]})
ANCHORS = [{"id": "a1", "kind": "site", "chrom": "c", "pos": 1000, "strand": ".", "label": "a1"},
           {"id": "a2", "kind": "site", "chrom": "c", "pos": 5000, "strand": ".", "label": "a2"}]


def piece(start, tf, mol="m1", rid="r1"):
    return {"dataset": "d", "id": rid, "molecule": mol, "start": start, "end": start + 400, "calls": {"tf": [[tf, tf + 20]]}}


def _inp(reads):
    return {"chrom": "c", "reads": reads, "anchors": ANCHORS, "datasets": ["d"]}


def test_a_piece_at_another_anchor_never_turns_this_anchors_state_dot():
    reads = [piece(800, 1000), piece(4800, 5000)]
    t = sr.state_table(sr.label_reads(_inp(reads), RULES), _inp(reads), RULES)
    assert [(r["anchor"], r["k"], r["n"]) for r in t] == [("a1", 1, 1), ("a2", 1, 1)]


def test_joint_states_join_by_molecule_in_any_order():
    x = [piece(800, 1000, "libA:r1"), piece(4800, 5000, "libA:r1"), piece(800, 1300, "libB:r1"), piece(4800, 5300, "libB:r1")]

    def run(reads):
        return sorted((r["key"], r["total"]) for r in sr.joint_states(sr.label_reads(_inp(reads), RULES), "a1", "a2", _inp(reads), RULES))
    assert run(x) == [("0|0", 1), ("1|1", 1)]
    assert run(list(reversed(x))) == run(x)


def test_table_equals_hub_when_a_molecule_has_records_at_two_anchors():
    from types import SimpleNamespace as N
    from services import state_rules_runtime as rt

    def row(rid, start, tf):
        return {"id": rid, "analysis_id": rid, "reference_start": start, "reference_end": start + 400, "_tf": tf}
    # r1: a piece at each anchor; r2: one piece at a1 and one just past a1's windows (in the padded region the hub
    # reads, never reaching a1's window): neither is '.' at a1.
    records = [row("r1", 800, 1000), row("r1", 4800, 5000), row("r2", 800, 1000), row("r2", 1060, 1200)]
    for r in records:
        if r["reference_start"] == 1060:
            r["reference_end"] = 1090

    class St:
        datasets = {"d": N()}
        dataset_order = ["d"]

        def build_working_set(self, ds, chrom, start, end, **kw):
            # Honours the region asked for, as the real working set does.
            got = [dict(r, layers={"tf": {"intervals": [[r["_tf"] - start, r["_tf"] + 20 - start]]}})
                   for r in records if r["reference_start"] < end and r["reference_end"] > start]
            return N(start=start, reads=got)
    state = St()
    inp = rt.build_input(state, rules=RULES, anchors=ANCHORS, dataset_ids=["d"])
    table = {(r["anchor"], r["state"]): (r["k"], r["n"]) for r in sr.state_table(sr.label_reads(inp, RULES), inp, RULES)}
    for a in ANCHORS:
        hit = {"stateSpec": {"rules": RULES, "anchor": a, "state": "bound", "mode": "rules"}, "datasets": ["d"],
               "start": a["pos"], "end": a["pos"] + 1}
        states, *_ = rt.hub_states(state, hit)
        hub = sum(1 for v in states.values() if v == "1"), sum(1 for v in states.values() if v != ".")
        assert hub == table[(a["id"], "bound")], a["id"]


def test_truncation_keeps_whole_molecules():
    from types import SimpleNamespace as N
    from services import state_rules_runtime as rt
    rows = [{"id": "a", "analysis_id": "a", "reference_start": 800, "reference_end": 1200, "layers": {}},
            {"id": "b", "analysis_id": "b#1", "reference_start": 800, "reference_end": 1200, "layers": {}},
            {"id": "b", "analysis_id": "b#2", "reference_start": 800, "reference_end": 1200, "layers": {}},
            {"id": "c", "analysis_id": "c", "reference_start": 800, "reference_end": 1200, "layers": {}}]
    rt_mol = rt._row_molecule
    try:
        rt._row_molecule = lambda r: r["id"]          # b#1 and b#2: one molecule
        state = N(datasets={"d": N()}, dataset_order=["d"],
                  build_working_set=lambda *a, **k: N(start=0, reads=[dict(r) for r in rows]))
        inp = rt.build_input(state, rules=RULES, anchors=ANCHORS[:1], dataset_ids=["d"], max_reads=2)
    finally:
        rt._row_molecule = rt_mol
    assert sorted(r["id"] for r in inp["reads"]) == ["a", "b#1", "b#2"]


def test_spanning_matches_a_row_by_its_analysis_id():
    from services import state_rules_runtime as rt
    spanning = {("aid", "lift:1"), ("lib", "r1", 100, 900)}
    a = {"id": "r1", "analysis_id": "lift:1", "library_id": "lib", "reference_start": 100, "reference_end": 900}
    b = dict(a, analysis_id="lift:2")             # another placement, same name and bounds
    # The same analysis row read over a wider region (a folded molecule's bounds grow with the query): still spanning.
    c = dict(a, reference_start=100, reference_end=2100)
    assert rt._row_spans(a, spanning) and not rt._row_spans(b, spanning) and rt._row_spans(c, spanning)


def _clipping_state(records):
    """A working set honouring its region and clipping calls to it, as working_sets does."""
    from types import SimpleNamespace as N

    class St:
        datasets = {"d": N()}
        dataset_order = ["d"]

        def build_working_set(self, ds, chrom, start, end, **kw):
            got = []
            for r in records:
                if r["reference_start"] < end and r["reference_end"] > start:
                    ivs = [[max(a, start) - start, min(b, end) - start] for a, b in r["_tf"] if b > start and a < end]
                    got.append(dict(r, layers={"tf": {"intervals": ivs}}))
            return N(start=start, reads=got)
    return St()


def test_e1_table_and_hub_agree_for_each_state_and_on_clipped_calls():
    from services import state_rules_runtime as rt
    rules = sr.normalize_rule_set({"states": [
        {"id": "narrow", "label": "N", "targetLayers": ["tf"], "sizeMin": 5, "sizeMax": 60, "window": {"from": -10, "to": 10}},
        {"id": "wide", "label": "W", "targetLayers": ["tf"], "sizeMin": 5, "sizeMax": 60, "window": {"from": -50, "to": 50}},
        {"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 110, "sizeMax": 500, "window": {"from": -20, "to": 20}}]})

    def rec(rid, s, e, tf):
        return {"id": rid, "analysis_id": rid, "reference_start": s, "reference_end": e, "_tf": tf}
    records = [rec("r1", 900, 1100, [[995, 1005]]), rec("r1", 1020, 1040, []),   # a piece only the wide state reaches
               rec("r2", 800, 1300, [[980, 1130]]),                                  # a 150 bp call near the edge
               rec("r3", 4800, 5200, [[4995, 5005]])]
    state = _clipping_state(records)
    anchors = ANCHORS
    inp = rt.build_input(state, rules=rules, anchors=anchors, dataset_ids=["d"])
    table = {(r["anchor"], r["state"]): (r["k"], r["n"]) for r in sr.state_table(sr.label_reads(inp, rules), inp, rules)}
    for a in anchors:
        for st in ("narrow", "wide", "big"):
            closure = {**rules, "states": [s for s in rules["states"] if s["id"] == st]}
            run = {"start": inp["start"], "end": inp["end"], "datasets": ["d"], "rules": rules}
            hit = {"stateSpec": {"rules": closure, "anchor": a, "state": st, "mode": "rules", "run": run},
                   "datasets": ["d"], "start": a["pos"], "end": a["pos"] + 1}
            states, *_ = rt.hub_states(state, hit)
            hub = sum(1 for v in states.values() if v == "1"), sum(1 for v in states.values() if v != ".")
            assert hub == table[(a["id"], st)], (a["id"], st, hub, table[(a["id"], st)])
    assert table[("a1", "narrow")] == (1, 2) and table[("a1", "wide")] == (0, 1) and table[("a1", "big")] == (1, 2)


def test_e2_a_real_hit_spec_replays_its_runs_query_and_equals_the_table():
    """The hit spec exactly as the browser makes it (golden.json hitSpec, written by pythonTwinGolden.test.ts) over a
    working set that clips calls to its region and caps reads: the hub's per-read states are the table's rows."""
    import json
    import os
    from types import SimpleNamespace as N
    from services import state_rules_runtime as rt
    root = os.path.join(os.path.dirname(__file__), "fixtures", "state_rules")
    fx = json.load(open(os.path.join(root, "input.json")))
    spec = json.load(open(os.path.join(root, "golden.json")))["hitSpec"]
    records = fx["reads"] + fx["folded"]
    asked = []

    class St:
        datasets = {d: N(data_type="bam", paths=[], path=None) for d in fx["datasets"]}
        dataset_order = list(fx["datasets"])

        def build_working_set(self, ds, chrom, start, end, **kw):
            if kw.get("read_ids") is None:   # the membership query (a whole-call lookup names its reads)
                asked.append((ds, start, end))
            got = []
            for r in records:
                if r["dataset"] != ds or not (r["start"] < end and r["end"] > start):
                    continue
                layers = {k: {"intervals": [[max(a, start) - start, min(b, end) - start] for a, b in v if b > start and a < end]}
                          for k, v in r["calls"].items()}
                got.append({"id": r["id"], "analysis_id": r.get("molecule") or r["id"], "reference_start": r["start"],
                            "reference_end": r["end"], "layers": layers})
            return N(start=start, reads=got)
    st = St()
    anchor = spec["anchor"]
    hit = {"stateSpec": spec, "datasets": spec["run"]["datasets"], "start": anchor["pos"], "end": anchor["pos"] + 1}
    hub, *_ = rt.hub_states(st, hit)
    run = spec["run"]
    table = rt.label(st, rules=run["rules"], anchors=[anchor], dataset_ids=run["datasets"], start=run["start"],
                     end=run["end"], layers=False, rows=True)
    want = {(r["dataset"], r.get("molecule", r["read"])): r["states"][spec["state"]]
            for r in table["rows"] if r["anchor"] == anchor["id"]}
    assert hub == want and len(want) > 5
    assert all((s0, e0) == (run["start"], run["end"]) for _d, s0, e0 in asked)   # the run's region, never the hit's


def test_e3_a_call_cut_by_the_region_is_read_whole_whatever_anchors_the_run_has():
    from types import SimpleNamespace as N
    from services import state_rules_runtime as rt
    rules = sr.normalize_rule_set({"states": [{"id": "big", "label": "B", "targetLayers": ["tf"], "sizeMin": 110,
                                               "sizeMax": 500, "window": {"from": -20, "to": 20}}]})
    rec = {"id": "r", "analysis_id": "r", "reference_start": 800, "reference_end": 1300}

    class St:
        datasets = {"d": N()}
        dataset_order = ["d"]

        def build_working_set(self, ds, chrom, start, end, **kw):
            # As working_sets does under State rules' unclipped working set: clipped to the region, the call's whole
            # reference span kept (source_intervals, audit 63 e8).
            a, b = max(980, start), min(1130, end)
            return N(start=start, reads=[dict(rec, layers={"tf": {"intervals": [[a - start, b - start, 150]],
                                                                   "source_intervals": [[980 - start, 1130 - start, 150]]}})])
    one = rt.label(St(), rules=rules, anchors=ANCHORS[:1], dataset_ids=["d"], layers=False)
    two = rt.label(St(), rules=rules, anchors=ANCHORS, dataset_ids=["d"], layers=False)
    k1 = {(r["anchor"]): (r["k"], r["n"]) for r in one["table"]}
    k2 = {(r["anchor"]): (r["k"], r["n"]) for r in two["table"]}
    assert k1["a1"] == k2["a1"] == (1, 1)


def test_e3_the_replay_lists_unevaluable_molecules_of_every_dataset():
    from types import SimpleNamespace as N
    from services import state_rules_runtime as rt
    rows = {"d1": [{"id": "p", "analysis_id": "p", "reference_start": 900, "reference_end": 1100,
                    "layers": {"tf": {"intervals": [[95, 115]]}}}],
            "d2": [{"id": "q", "analysis_id": "q", "reference_start": 990, "reference_end": 1200, "layers": {}}]}

    class St:
        datasets = {"d1": N(), "d2": N()}
        dataset_order = ["d1", "d2"]

        def build_working_set(self, ds, chrom, start, end, **kw):
            out = []
            for r in rows[ds]:
                out.append(dict(r, layers={k: {"intervals": [[a + 900 - start, b + 900 - start] for a, b in v["intervals"]]}
                                           for k, v in r["layers"].items()}))
            return N(start=start, reads=out)
    run = {"start": 900, "end": 1300, "datasets": ["d1", "d2"], "rules": RULES}
    hit = {"stateSpec": {"rules": RULES, "anchor": ANCHORS[0], "state": "bound", "mode": "rules", "run": run},
           "datasets": ["d1", "d2"], "start": 1000, "end": 1001}
    states, *_ = rt.hub_states(St(), hit)
    assert states == {("d1", "p"): "1", ("d2", "q"): "."}


def test_e3_duplicate_anchor_ids_count_each_molecule_once():
    reads = [piece(800, 1000)]
    dup = {"chrom": "c", "reads": reads, "anchors": [ANCHORS[0], dict(ANCHORS[0])], "datasets": ["d"]}
    t = sr.state_table(sr.label_reads(dup, RULES), dup, RULES)
    assert [(r["anchor"], r["k"], r["n"]) for r in t] == [("a1", 1, 1)]


def test_e3_a_layer_name_with_a_trailing_newline_is_refused_as_in_ts():
    r = sr.normalize_rule_set({"states": [{"id": "s", "targetLayers": ["tf\n"]}]})
    assert r["states"][0]["targetLayers"] == []
