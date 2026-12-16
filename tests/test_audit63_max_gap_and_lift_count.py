"""Two read-filter gaps found by audit 63 batch 3 (both predate the audit, 3.1.3 included).

1. Hide terminal gaps / Max gap is a read filter: the view hides a read whose first or last call lies further than Max
   gap from its alignment end. Every analysis, scan input, export and Python twin follows it (the request's
   ``max_terminal_gap``, ReadPolicy.max_terminal_gap), and it is in the cache and job keys. Analysis loads that draw
   no hidden gaps (``hide_terminal_gaps=False``) still apply the rule.
2. Min footprints is a whole-record count: a live-lift row is judged by its source record's footprint calls, never by
   the calls its view (or an analysis's anchor window) crops in.
"""
from __future__ import annotations

import ast
from array import array
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = str(ROOT / "tests" / "fixtures" / "fibertools_frame" / "ft0.6.2_addnuc_fire.bam")
BROWSER = ROOT / "browser"


# ── 1. Max gap ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _analysis_load(**kw):
    """An analysis-style load: every record, no hidden-gap geometry (as Quantify / State rules / MSP paths ask)."""
    from services.compact_read_loader import build_compact_reads_from_bam
    return build_compact_reads_from_bam(FIXTURE, "chrT", 0, 8000, spanning_only=False, include_layers=False,
                                        hide_terminal_gaps=False, include_duplicates=True, include_qcfail=True,
                                        min_footprints=0, **kw)


def test_fixture_reads_are_hidden_by_the_view_at_max_gap_200():
    from services.compact_read_loader import build_compact_reads_from_bam
    shown = lambda t: build_compact_reads_from_bam(FIXTURE, "chrT", 0, 8000, spanning_only=False,
                                                   hide_terminal_gaps=True, terminal_gap_threshold=t)
    assert len(shown(500)) == 2 and shown(200) == []


def test_analysis_loads_follow_the_request_max_gap():
    """Red before: an analysis load (hide_terminal_gaps=False) kept both reads at Max gap 200."""
    from services.signal_evidence import max_terminal_gap_for_request
    assert len(_analysis_load()) == 2                        # outside a request: the load's own geometry
    with max_terminal_gap_for_request(200):
        assert _analysis_load() == []
    with max_terminal_gap_for_request(500):
        assert len(_analysis_load()) == 2
    with max_terminal_gap_for_request(0):                    # Hide terminal gaps off
        assert len(_analysis_load()) == 2
    with max_terminal_gap_for_request(200):                  # an explicit rule wins (a layer merge, a source decode)
        assert len(_analysis_load(terminal_gap_rule=0)) == 2


@pytest.mark.parametrize("threshold", [0, 50, 200, 500, 5000])
def test_record_path_decision_matches_the_read_track(threshold):
    """The record loops' terminal-gap decision is the loader's own (parity with the display load)."""
    import pysam
    from services.compact_read_loader import build_compact_reads_from_bam, gap_record_key
    from services.signal_bam_input import terminal_gap_rejected
    shown = {(r["id"], r["reference_start"]) for r in build_compact_reads_from_bam(
        FIXTURE, "chrT", 0, 8000, spanning_only=False, hide_terminal_gaps=threshold > 0,
        terminal_gap_threshold=threshold, include_duplicates=True, include_qcfail=True)}
    gone = terminal_gap_rejected(FIXTURE, "chrT", 0, 8000, threshold)
    with pysam.AlignmentFile(FIXTURE) as bam:
        records = [r for r in bam.fetch("chrT", 0, 8000)]
        for r in records:
            assert (gap_record_key(r) in gone) == ((r.query_name, r.reference_start) not in shown)
        assert terminal_gap_rejected(FIXTURE, "chrT", 0, 8000, threshold, records=records) == gone


def _policy(**kw):
    from services.read_policy import ReadPolicy
    base = dict(hide_uncalled=False, min_footprints=0, min_fp_quality=0, include_duplicates=True, include_qcfail=True,
                spanning=False, signal=(False, False, False, False), quality=())
    return ReadPolicy(**{**base, **kw})


def test_find_classes_and_scan_inputs_leave_out_what_max_gap_hides():
    from services.signal_bam_input import EmptyCohortError, filtered_bam_inputs, loader_matches_display
    region = dict(chrom="chrT", start=0, end=8000)
    assert loader_matches_display(_policy(max_terminal_gap=0))
    assert not loader_matches_display(_policy(max_terminal_gap=500))   # the engine's loader has no terminal-gap rule
    with filtered_bam_inputs([dict(paths=[FIXTURE])], region, _policy(max_terminal_gap=500)) as (inputs, _):
        import pysam
        with pysam.AlignmentFile(inputs[0]["paths"][0]) as bam:
            assert len(list(bam.fetch())) == 2
    with pytest.raises(EmptyCohortError) as err:
        with filtered_bam_inputs([dict(paths=[FIXTURE])], region, _policy(max_terminal_gap=200)):
            pass
    assert err.value.counts["terminal_gap"] == 2 and "Max gap" in str(err.value)


def test_nucleosome_record_loops_follow_max_gap():
    pytest.importorskip("fiberhmm.scan.reads")
    import pysam
    from services.nuc.inputs import browser_filters_key, iter_policy_records
    base = {"uncalled": "include", "min_footprints": 0, "min_fp_quality": 0}
    with pysam.AlignmentFile(FIXTURE) as bam:
        assert len(list(iter_policy_records(bam, "chrT", 0, 8000, {**base, "max_terminal_gap": 500}))) == 2
        assert list(iter_policy_records(bam, "chrT", 0, 8000, {**base, "max_terminal_gap": 200})) == []
    # 3.1.4: written at every value (absent: a policy from before the rule); test_audit63_max_gap_paths
    assert browser_filters_key({**base, "max_terminal_gap": 200}) != browser_filters_key({**base, "max_terminal_gap": 500})


def test_states_hidden_names_follow_max_gap():
    from types import SimpleNamespace
    from services.scan.states import hidden_names
    ds = SimpleNamespace(paths=[FIXTURE], data_type="bam")
    state = SimpleNamespace(datasets={"d": ds})
    import pysam
    with pysam.AlignmentFile(FIXTURE) as bam:
        names = {r.query_name for r in bam.fetch()}
    assert hidden_names(state, "d", "chrT", 0, 8000, _policy(max_terminal_gap=500)) == set()
    assert hidden_names(state, "d", "chrT", 0, 8000, _policy(max_terminal_gap=200)) == names


def test_policy_snapshot_keys_and_round_trips_max_gap():
    from services.read_policy import ReadPolicy, policy_from_dict
    from services.signal_evidence import (max_terminal_gap_for_request, read_policy_key, request_max_terminal_gap)
    default, tight = _policy(), _policy(max_terminal_gap=200)
    assert default.max_terminal_gap == 500
    assert default.key() == _policy(max_terminal_gap=500).key() and len(default.key()) == 9   # earlier keys unchanged
    assert tight.key() != default.key() and tight.key_without_spanning() != default.key_without_spanning()
    assert policy_from_dict(tight.as_dict()).max_terminal_gap == 200
    assert policy_from_dict({"min_footprints": 5}).max_terminal_gap == 500
    assert tight.as_query()["max_terminal_gap"] == "200" and "max_terminal_gap" not in default.as_query()
    assert request_max_terminal_gap() == 500 and read_policy_key() == ()
    with max_terminal_gap_for_request(200):
        assert ReadPolicy.capture().max_terminal_gap == 200
        assert read_policy_key()[-2:] == ("max_terminal_gap", 200)
    with tight.applied():
        assert request_max_terminal_gap() == 200


def test_requests_carry_max_gap_into_every_analysis(tmp_path):
    """Middleware: absent means the browser's default (500); a request's value reaches the shared loaders."""
    import server as srv
    from plugins import init_context
    from services.local_auth import auth_headers
    from starlette.testclient import TestClient
    old = srv.state
    srv.state = srv.BrowserState(None, None, None, None)
    init_context(srv.state)
    try:
        srv.state.add_dataset("d", FIXTURE)
        client = TestClient(srv.app, headers=auth_headers())
        query = dict(dataset_id="d", chrom="chrT", start=0, end=8000, hide_terminal_gaps="false", spanning="false",
                     min_footprints=0, full_working_set="true")
        for path in ("/api/reads/compact",):
            plain = client.get(path, params=query)
            tight = client.get(path, params={**query, "max_terminal_gap": 200})
            off = client.get(path, params={**query, "max_terminal_gap": 0})
            assert plain.status_code == tight.status_code == off.status_code == 200, tight.text
            assert len(plain.json()["reads"]) == 2 and len(off.json()["reads"]) == 2
            assert tight.json()["reads"] == []
    finally:
        srv.state = old
        init_context(old)


def test_python_client_sends_max_gap():
    from browser_client import BrowserClient
    b = BrowserClient.__new__(BrowserClient)
    b._read_policy = {}
    assert "max_terminal_gap" not in b._policy_query()
    b.set_read_policy(max_terminal_gap=200)
    assert b._policy_query()["max_terminal_gap"] == "200"
    b.set_read_policy(max_terminal_gap=0)
    assert b._policy_query()["max_terminal_gap"] == "0"
    with pytest.raises(ValueError):
        b.set_read_policy(max_terminal_gap=-1)


# Paths that load reads with the terminal-gap rule off on purpose ("module::function" -> why).
GAP_RULE_EXEMPT = {
    "services/working_sets.py::_load_broad_reads": "layer rows merged into reads already loaded under the read policy",
    "services/scan/live_evidence.py::evidence": "fiberhmm-scan live-lift inputs: the scan's read policy (scan/planning)",
    "services/differences/workspace.py::_query_annotations": "one named read's alternate annotation (no read set)",
    "services/lift/live_lift.py::<module>": "the source decode: compose applies the rule to each lifted record",
}


def _functions_with_gap_rule_off():
    found = set()
    for path in (BROWSER / "services").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = str(path.relative_to(BROWSER))
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        for node in ast.walk(tree):
            off = (isinstance(node, ast.keyword) and node.arg == "terminal_gap_rule"
                   and isinstance(node.value, ast.Constant) and node.value.value == 0)
            if not off:
                continue
            up = node
            while up in parents and not isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)):
                up = parents[up]
            found.add(f"{rel}::{up.name if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)) else '<module>'}")
    return found


def test_every_terminal_gap_opt_out_says_why():
    found = _functions_with_gap_rule_off()
    assert not sorted(found - set(GAP_RULE_EXEMPT)), "terminal_gap_rule=0 outside GAP_RULE_EXEMPT"
    assert not sorted(set(GAP_RULE_EXEMPT) - found), "stale GAP_RULE_EXEMPT entries"


def test_every_record_loop_judges_max_gap():
    """A record loop that decides membership with record_exclusion also passes its window's terminal-gap decision."""
    missing = []
    for path in (BROWSER / "services").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "record_exclusion":
                if not any(k.arg == "gap_rejected" for k in node.keywords):
                    missing.append(str(path.relative_to(BROWSER)))
    # plots_random_reads decides Max gap on its candidates after the key (terminal_gap_rejected(records=...)).
    assert sorted(set(missing)) == ["services/plots_random_reads.py"]
    assert "terminal_gap_rejected" in (BROWSER / "services" / "plots_random_reads.py").read_text(encoding="utf-8")


# ── 2. Live-lift Min footprints: whole record ─────────────────────────────────────────────────────────────────────────

def test_lifted_rows_count_their_whole_record():
    from services.read_selection import count_footprints
    row = {"intervals": [[0, 10, 10]], "live_lift": {"record": "r", "footprints": 7, "calls": {"intervals": [0]}}}
    assert count_footprints(row) == 7
    legacy = {"intervals": [[0, 10, 10]], "live_lift": {"record": "r", "calls": {"intervals": [0]}}}
    assert count_footprints(legacy) == 1


@pytest.fixture
def lift_client(tmp_path, monkeypatch):
    import sys
    sys.path.insert(0, str(ROOT / "tests"))
    import server as srv
    from plugins import init_context
    from services.local_auth import auth_headers
    from services.lift import live_lift as ll
    from starlette.testclient import TestClient
    from live_lift_fixtures import MAT, make_record, write_bam, write_toy_sidecar
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    ll.clear_selection_cache()
    ll.clear_primary_cache()
    old = srv.state
    srv.state = srv.BrowserState(None, None, None, None)
    init_context(srv.state)
    client = TestClient(srv.app, headers=auth_headers())
    manifest = write_toy_sidecar(tmp_path / "map")
    # One source record, 2000 bp at MAT:100 (chain c0: source 0 -> target 1000), three footprint calls at query
    # 100, 900, 1600 (target 1200, 2000, 2700).
    tags = (("ns", array("I", [100, 900, 1600])), ("nl", array("I", [150, 150, 150])))
    bam = write_bam(tmp_path / "src.bam", lambda h: [make_record(h, "mol", MAT, 100, "2000M", tags=tags)])
    native = write_bam(tmp_path / "native.bam", lambda h: [make_record(h, "nat", "chrT", 1100, "2000M", tags=tags)],
                       contigs=(("chrT", 20_000),))
    did = client.post("/api/lift/datasets", json={"paths": [bam], "manifest": manifest}).json()["dataset"]["id"]
    srv.state.add_dataset("native", native)
    try:
        yield client, did
    finally:
        srv.state = old
        init_context(old)


@pytest.mark.parametrize("dataset", ["lifted", "native"])
def test_min_footprints_verdict_does_not_depend_on_the_window(lift_client, dataset):
    """Red before (lifted): a window holding one of the record's three calls dropped it at Min footprints 2."""
    client, did = lift_client
    ds = did if dataset == "lifted" else "native"
    for full in ("true", "false"):
        for start, end in ((1100, 3100), (1150, 1400)):   # the whole record; one call's anchor window
            for mf, want in ((2, 1), (3, 1), (4, 0)):
                r = client.get("/api/reads/compact", params=dict(
                    dataset_id=ds, chrom="chrT", start=start, end=end, min_footprints=mf, spanning="false",
                    hide_terminal_gaps="false", full_working_set=full))
                assert r.status_code == 200, r.text
                assert len(r.json()["reads"]) == want, (full, start, end, mf)


def test_quantify_twin_carries_max_gap():
    from services.meta_locus_numbers import read_filters, read_filters_text
    assert read_filters({})["max_terminal_gap"] == 500
    assert read_filters({"hideTerminalGaps": True, "terminalGapThreshold": 200})["max_terminal_gap"] == 200
    assert read_filters({"hideTerminalGaps": False, "terminalGapThreshold": 200})["max_terminal_gap"] == 0
    assert read_filters_text(read_filters({})) == "Min footprints 5"
    assert read_filters_text(read_filters({"terminalGapThreshold": 200})).endswith("Max gap 200 bp")
    assert read_filters_text(read_filters({"hideTerminalGaps": False})).endswith("terminal gaps kept")


# ── Codex r10 ──────────────────────────────────────────────────────────────────────────────────────────────────────

def test_record_gap_decision_follows_min_footprint_quality(tmp_path):
    """r10 H1: below Min footprint quality a read's first calls do not count, so its terminal gap grows."""
    import pysam
    from services.compact_read_loader import build_compact_reads_from_bam, gap_record_key
    from services.signal_bam_input import terminal_gap_rejected
    header = pysam.AlignmentHeader.from_dict({"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "c", "LN": 10000}]})
    r = pysam.AlignedSegment(header)
    r.query_name, r.reference_id, r.reference_start = "q", 0, 0
    r.query_sequence, r.cigarstring = "A" * 4000, "4000M"
    r.set_tag("ns", array("I", [100, 1200, 2000, 2800, 3700]))
    r.set_tag("nl", array("I", [150] * 5))
    r.set_tag("nq", array("B", [10, 210, 210, 210, 210]))
    path = str(tmp_path / "q.bam")
    with pysam.AlignmentFile(path, "wb", header=header) as out:
        out.write(r)
    pysam.index(path)
    shown = lambda q: build_compact_reads_from_bam(path, "c", 0, 4000, spanning_only=False, min_fp_quality=q,
                                                   hide_terminal_gaps=True, terminal_gap_threshold=500)
    assert len(shown(0)) == 1 and shown(100) == []
    assert terminal_gap_rejected(path, "c", 0, 4000, 500) == frozenset()
    assert terminal_gap_rejected(path, "c", 0, 4000, 500, min_fp_quality=100) == {gap_record_key(r)}


def test_worker_processes_get_the_resolved_gap_rule():
    """r10 H4: a spawned decode worker has no request context; the rule travels in its options."""
    from services.parallel_reads import _gap_rule
    from services.signal_evidence import max_terminal_gap_for_request
    with max_terminal_gap_for_request(200):
        assert _gap_rule({"hide_terminal_gaps": False}) == {"terminal_gap_rule": 200}
        assert _gap_rule({"terminal_gap_rule": 0}) == {}
    assert _gap_rule({"hide_terminal_gaps": False}) == {"terminal_gap_rule": 0}
    assert _gap_rule({"hide_terminal_gaps": True, "terminal_gap_threshold": 300}) == {"terminal_gap_rule": 300}


def test_ma_only_lifted_rows_carry_their_whole_count(tmp_path):
    """r10 M1: a record with footprints only in MA counts them whole (no ns/nl)."""
    import pysam
    from services.compact_read_loader import build_compact_reads_from_bam
    header = pysam.AlignmentHeader.from_dict({"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "c", "LN": 10000}]})
    r = pysam.AlignedSegment(header)
    r.query_name, r.reference_id, r.reference_start = "m", 0, 0
    r.query_sequence, r.cigarstring = "A" * 2000, "2000M"
    r.set_tag("MA", "2000;tf+Q:101-20,301-20,501-20,701-20,901-20,1101-20")
    path = str(tmp_path / "m.bam")
    with pysam.AlignmentFile(path, "wb", header=header) as out:
        out.write(r)
    pysam.index(path)
    rows = build_compact_reads_from_bam(path, "c", 0, 2000, spanning_only=False, include_lift_meta=True,
                                        hide_terminal_gaps=False)
    assert rows and rows[0].get("_fiberbrowser_footprint_count") == 6
