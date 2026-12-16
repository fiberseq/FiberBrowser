"""Every analysis uses the reads the read track shows (3.1.2): Min footprints' threshold, not only its uncalled-read
rule, reaches clustering, Plots, footprint sizes, the nucleosome panel, Find classes, variants and the record loops.

A request carries the browser's value as ``min_footprints`` (-1: "All reads, including uncalled"); an analysis
request without it uses the browser's default, 5 (services/signal_evidence.request_min_footprints). The display read
routes keep their explicit parameter (absent: 0).

One synthetic BAM: well-called reads (8 MA nucleosome calls), under-called reads (2 calls, an under-deaminated
molecule) and uncalled reads (no calls).
"""
from __future__ import annotations

from array import array

import pysam
import pytest

from models.domain import Dataset
from services.analysis_query import AnalysisReadQuery
from services.signal_evidence import min_footprints_for_request, request_min_footprints
from state.browser_state import BrowserState

CHROM = "chrQ"
LENGTH = 1200
WELL = {f"well_{i}" for i in range(4)}
UNDER = {f"under_{i}" for i in range(4)}
UNCALLED = {f"uncalled_{i}" for i in range(3)}
# Legacy ns/nl arrays (a footprint layer, so Min footprints applies in the read track too), and one MA kind.
WELL_TAGS = [("ns", array("I", [1 + 140 * k for k in range(8)])), ("nl", array("I", [120] * 8))]
UNDER_TAGS = [("ns", array("I", [100, 700])), ("nl", array("I", [147, 147]))]
UNDER_MA = [("MA", f"{LENGTH};nuc+Q:101-147,701-147")]


def _write(path):
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": CHROM, "LN": 20_000}]}
    rows = [(n, 1000 + 7 * i, WELL_TAGS) for i, n in enumerate(sorted(WELL))] + \
        [(n, 1003 + 7 * i, UNDER_MA if i == 0 else UNDER_TAGS) for i, n in enumerate(sorted(UNDER))] + \
        [(n, 1005 + 7 * i, []) for i, n in enumerate(sorted(UNCALLED))]
    rows.sort(key=lambda r: r[1])
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for name, start, tags in rows:
            read = pysam.AlignedSegment(out.header)
            read.query_name, read.reference_id, read.reference_start = name, 0, start
            read.mapping_quality = 60
            read.query_sequence = "ACGT" * (LENGTH // 4)
            read.cigarstring = f"{LENGTH}M"
            for tag, value in tags:
                read.set_tag(tag, value)
            out.write(read)
    pysam.index(str(path))
    return str(path)


@pytest.fixture
def bam(tmp_path):
    return _write(tmp_path / "under_called.bam")


def _state(path):
    state = BrowserState(None)
    state.drop_short_terminal_footprints = False
    dataset = Dataset("ds", [path], "ds", data_type="bam")
    dataset.available_layers = {"footprint": True, "nuc": True}
    state.datasets["ds"] = dataset
    state.dataset_order.append("ds")
    return state


def _ids(state, **kw):
    q = AnalysisReadQuery.from_request(state, chrom=CHROM, start=900, end=2400, dataset_id="ds", **kw)
    return {r["id"] for r in q.build_working_set(state, "ds").reads}


def test_the_request_value_and_its_default():
    assert request_min_footprints() == 5
    for raw, want in (("0", 0), ("12", 12), ("-1", 0), ("junk", 5)):
        with min_footprints_for_request(raw):
            assert request_min_footprints() == want
    from services.signal_evidence import request_hide_uncalled
    with min_footprints_for_request("-1"):
        assert request_hide_uncalled() is False   # "All reads, including uncalled"


def test_analyses_follow_min_footprints(bam):
    state = _state(bam)
    assert _ids(state) == WELL                      # the default (5): under-called and uncalled reads left out
    with min_footprints_for_request("0"):
        assert _ids(state) == WELL | UNDER          # every called read
    with min_footprints_for_request("-1"):
        assert _ids(state) == WELL | UNDER | UNCALLED
    with min_footprints_for_request("3"):
        assert _ids(state) == WELL
    assert _ids(state, min_footprints=0) == WELL | UNDER   # an explicit value wins
    # The plain working-set entry (plugins, Differences, hub states) too.
    assert {r["id"] for r in state.build_working_set("ds", CHROM, 900, 2400).reads} == WELL
    assert {r["id"] for r in state.build_working_set("ds", CHROM, 900, 2400, min_footprints=-1).reads} == WELL | UNDER | UNCALLED


def test_the_record_rule_counts_footprint_calls(bam):
    from services.bam_tags import record_footprint_count, record_passes_call_rule
    with pysam.AlignmentFile(bam) as f:
        reads = {r.query_name: r for r in f.fetch(CHROM)}
    assert record_footprint_count(reads["well_0"]) == 8 and record_footprint_count(reads["under_0"]) == 2
    assert record_footprint_count(reads["uncalled_0"]) == 0
    kept = lambda **kw: {n for n, r in reads.items() if record_passes_call_rule(r, **kw)}   # noqa: E731
    assert kept() == WELL
    assert kept(hide_uncalled=True, min_footprints=0) == WELL | UNDER
    assert kept(hide_uncalled=False) == WELL | UNDER | UNCALLED          # "All reads, including uncalled"
    with min_footprints_for_request("0"):
        assert kept() == WELL | UNDER


def test_cluster_sample_and_job_keys_carry_the_threshold():
    from services.background_work import _job_key
    from services.signal_evidence import read_call_key
    keys = set()
    for raw in (None, "0", "-1", "9"):
        with min_footprints_for_request(raw):
            keys.add((repr(_job_key("x")), read_call_key()))
    assert len(keys) == 4


@pytest.mark.parametrize("raw,want", [(None, WELL), ("0", WELL | UNDER), ("-1", WELL | UNDER | UNCALLED)])
def test_the_nucleosome_panel_reads_follow_it(bam, raw, want):
    from services.nuc.calibration import calibration_filters
    from services.nuc.inputs import browser_filters_key, browser_read_policy, keeps_uncalled
    with min_footprints_for_request(raw):
        policy = browser_read_policy(_state(bam))
    with pysam.AlignmentFile(bam) as f:
        assert {r.query_name for r in f.fetch(CHROM) if keeps_uncalled(r, policy["filters"])} == want
    from services.scan.planning import scan_filter_supported
    # In the calibration's identity only where FiberHMM's engine applies it (3.3.1 or later), and above its default (0).
    assert ("min_footprints" in calibration_filters(policy["filters"])) is (scan_filter_supported("min_footprints")
                                                                             and raw is None)
    assert browser_filters_key(policy["filters"])[1] == (5 if raw is None else 0)


def test_find_classes_inputs_are_the_reads_the_view_shows(bam):
    from services.signal_bam_input import filtered_bam_inputs
    region = dict(chrom=CHROM, start=900, end=2400)
    for raw, want in ((None, WELL), ("0", WELL | UNDER), ("-1", WELL | UNDER | UNCALLED)):
        with min_footprints_for_request(raw), filtered_bam_inputs([dict(dataset_id="ds", paths=[bam])], region) as (inputs, _):
            with pysam.AlignmentFile(inputs[0]["paths"][0]) as f:
                assert {r.query_name for r in f.fetch(CHROM)} == want
    with min_footprints_for_request("50"), pytest.raises(ValueError, match="No reads pass the current filters"):
        with filtered_bam_inputs([dict(dataset_id="ds", paths=[bam])], region):
            pass


def test_scans_pass_it_when_fiberhmm_has_it_and_say_so_otherwise(monkeypatch):
    from fiberhmm.scan import reads as fh_reads
    from services.scan import planning
    supported = "min_footprints" in fh_reads.DEFAULT_READ_POLICY["filters"]
    assert planning.scan_supports_min_footprints() is supported
    note = planning.plan_note({"signal_filters_note": None, "min_footprints_note": planning.MIN_FOOTPRINTS_SCAN_NOTE})
    assert note == "Min footprints not applied to this scan: needs FiberHMM 3.3.1 or later"
    monkeypatch.setitem(fh_reads.DEFAULT_READ_POLICY, "filters", {**fh_reads.DEFAULT_READ_POLICY["filters"], "min_footprints": 0})
    assert planning.scan_supports_min_footprints() is True


def test_variant_scans_and_sv_cohorts_follow_it():
    from services.sv_evidence import call_rule_keeps, select_cohort
    from services.variants_endpoint import scan_params
    assert scan_params({})["min_footprints"] == 5
    assert scan_params({"min_footprints": -1})["hide_uncalled"] is False
    assert scan_params({"min_footprints": 0})["min_footprints"] == 0
    entries = [{"id": "w", "fp_calls": 8}, {"id": "u", "fp_calls": 2}, {"id": "n", "fp_calls": 0, "uncalled": True},
               {"id": "layer_row"}]
    assert {c["id"] for c in select_cohort(entries, hide_uncalled=True)} == {"w", "layer_row"}
    with min_footprints_for_request("0"):
        assert {c["id"] for c in select_cohort(entries, hide_uncalled=True)} == {"w", "u", "layer_row"}
    assert call_rule_keeps(entries[2], False)   # all reads


def test_routes_follow_the_request(client, bam):
    did = client.post("/api/datasets/add", json={"path": bam, "label": "under"}).json()
    did = did.get("id") or did.get("dataset_id") or (did.get("dataset") or {}).get("id")
    try:
        def vplot(**q):
            r = client.post("/api/cluster/vplot", params=dict(chrom=CHROM, region_start=900, region_end=2400, **q),
                            json={"group_by": "all", "raw_values": True, "dataset_ids": [did]})
            assert r.status_code == 200, r.text
            return next(iter(r.json()["data"][did].values()))["n_reads"]
        def shown(mf):
            r = client.get("/api/reads/compact", params=dict(chrom=CHROM, start=900, end=2400, dataset_id=did, min_footprints=mf))
            return {x["id"] for x in r.json()["reads"]}
        assert shown(5) == WELL                       # what the read track shows at the default
        assert vplot() == len(WELL)
        assert vplot(min_footprints=0) == len(WELL | UNDER)
        assert vplot(min_footprints=-1) == len(WELL | UNDER | UNCALLED)
        # The display route keeps its documented default (0: every called read) unless asked.
        shown = client.get("/api/reads/compact", params=dict(chrom=CHROM, start=900, end=2400, dataset_id=did))
        assert {r["id"] for r in shown.json()["reads"]} == WELL | UNDER
    finally:
        client.delete(f"/api/datasets/{did}")


def test_the_python_client_uses_the_browsers_default():
    """Parity: BrowserClient's analyses send the browser's Min footprints default (5) or leave it to the server's."""
    import inspect
    from browser_client import BrowserClient
    assert inspect.signature(BrowserClient.cluster).parameters["min_footprints"].default is None   # policy, else 5
    assert inspect.signature(BrowserClient.quantify_window).parameters["min_footprints"].default is None   # 5 on the server
    sent = {}
    c = BrowserClient.__new__(BrowserClient)
    c._read_policy = {}
    c._post = lambda path, data=None, params=None, **kw: sent.update(path=path, params=params) or {}
    c.cluster([0], chrom=CHROM, start=0, end=100)
    assert sent["path"] == "/api/cluster" and sent["params"]["min_footprints"] == 5


def test_sv_cohorts_follow_footprint_quality():
    """A footprint-quality gate drops low-quality calls before Min footprints counts them (as the read track)."""
    from services.signal_evidence import read_filters_for_request
    from services.sv_evidence import call_rule_keeps
    entry = {"id": "q", "fp_calls": 8, "fp_quals": [10] * 6 + [250] * 2}
    assert call_rule_keeps(entry, True, 5)
    with read_filters_for_request(200, None):
        assert not call_rule_keeps(entry, True, 5)
        assert call_rule_keeps({"id": "noq", "fp_calls": 8, "fp_quals": None}, True, 5)   # no quality bytes: all count


def test_find_classes_name_selection_and_shared_molecules_skip_hidden_records(bam):
    from services.consensus_molecules import shared_molecules
    region = dict(chrom=CHROM, start=900, end=2400)
    shared = shared_molecules([dict(dataset_id="A", paths=[bam], chemistry="ddda"),
                               dict(dataset_id="B", paths=[bam], chemistry="ddda")], region)
    names = {n for by in shared.values() for ns in by.values() for n in ns}
    assert names and names <= WELL   # under-called and uncalled copies never decide sharing
