"""Merge audit 63 Codex r1 #10: an association's duplicate / QC-fail options default to the request's read policy
(the read track's toggles, the Python client's set_read_policy); a request's own options win."""
from services import signal_evidence as se
from services.hub.assoc import normalize_request

REQ = {"mode": "M2", "a": {"kind": "anchors", "anchors": [{"chrom": "chr1", "pos": 10}]}, "response": {"kind": "phasing"}}


def _opts(req):
    return normalize_request(req)["options"]


def test_omitted_options_follow_the_request():
    assert (_opts(REQ)["includeDuplicates"], _opts(REQ)["includeQcFail"]) == (False, False)
    t1, t2 = se._include_duplicates.set(True), se._include_qcfail.set(True)
    try:
        o = _opts(REQ)
        assert (o["includeDuplicates"], o["includeQcFail"]) == (True, True)
        o = _opts({**REQ, "options": {"includeDuplicates": False}})
        assert (o["includeDuplicates"], o["includeQcFail"]) == (False, True)
    finally:
        se._include_qcfail.reset(t2)
        se._include_duplicates.reset(t1)


def test_differential_leaves_out_the_hidden_reads(monkeypatch):
    """Merge audit 63 Codex r1 #5: Differential's groups leave out the body's hidden_reads."""
    from services import differential_run as dr
    states = {"d1": {"r1": ["1"], "r2": ["0"], "r3": ["1"]}, "d2": {"s1": ["0"], "s2": ["1"]}}
    monkeypatch.setattr(dr, "_states_for", lambda state, refs, cancelled: (states, {}))
    body = {"features": [{"key": "f", "refs": [{"kind": "fp-class"}]}], "groups": {"A": {"datasets": ["d1"]}, "B": {"datasets": ["d2"]}},
            "min_reads": 1}
    row = dr.run_differential(None, body)["rows"][0]
    assert (row["kA"], row["nA"]) == (2, 3)
    row = dr.run_differential(None, {**body, "hidden_reads": {"d1": ["r1"]}})["rows"][0]
    assert (row["kA"], row["nA"], row["kB"], row["nB"]) == (1, 2, 1, 2)


def test_differential_and_association_carry_the_spanning_view(monkeypatch):
    """Merge audit 63 Codex r2 #7: the browser's Spanning view (body / request ``view``) reaches the class states that
    Differential and association read (feature_states.states_view); an invalid view is dropped."""
    from services import differential_run as dr
    from services import feature_states as fs
    seen = []
    monkeypatch.setattr(dr, "_states_for", lambda state, refs, cancelled: (seen.append(fs._VIEW.get()) or {"d1": {"r1": ["1"]}}, {}))
    body = {"features": [{"key": "f", "refs": [{"kind": "fp-class"}]}], "groups": {"A": {"datasets": ["d1"]}, "B": {"datasets": ["d1"]}},
            "min_reads": 1, "view": {"chrom": "chrT", "start": 150, "end": 700}}
    dr.run_differential(None, body)
    assert seen[-1] == {"chrom": "chrT", "start": 150, "end": 700} and fs._VIEW.get() is None
    assert normalize_request({**REQ, "view": {"chrom": "chrT", "start": 150, "end": 700}})["view"] == {"chrom": "chrT", "start": 150, "end": 700}
    assert "view" not in normalize_request({**REQ, "view": {"chrom": "chrT"}})
