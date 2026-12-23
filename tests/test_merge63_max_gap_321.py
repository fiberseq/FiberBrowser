"""Merge audit 63 (3.2 merge into Variants 3.2.1): Hide terminal gaps / Max gap is a read filter for the Variants paths.

On ``ft0.6.2_addnuc_fire.bam`` (chrT, two 8 kb reads) the read track shows both reads at Max gap 500 and 0 (off) and
none at 200. The SNP scan's and allele reader's records (variants_endpoint._records, which also feed the SNP states
of the hub and Genotype), the scan cache's identity and the client's scan key follow the request's Max gap, and the
Python twin's one read snapshot (_variants_reads) carries it from the browser's read query, the client's policy and the
call.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from services import variants_endpoint as ve
from services.signal_bam_input import window_gap_rejected
from services.signal_evidence import max_terminal_gap_for_request

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = str(ROOT / "tests" / "fixtures" / "fibertools_frame" / "ft0.6.2_addnuc_fire.bam")
GAPS = [(500, 2), (200, 0), (0, 2)]


def _state(tmp_path):
    from state.browser_state import BrowserState
    bam = tmp_path / "gap.bam"
    shutil.copy(FIXTURE, bam)
    shutil.copy(FIXTURE + ".bai", str(bam) + ".bai")
    state = BrowserState(None, None, None, None)
    return state, state.add_dataset("g", str(bam), label="g").id


@pytest.mark.parametrize("gap, n", GAPS)
def test_scan_and_allele_records_follow_the_request_max_gap(tmp_path, gap, n):
    st, ds = _state(tmp_path)
    dataset = st.datasets[ds]
    with max_terminal_gap_for_request(gap):
        got = list(ve._records(st, dataset, "chrT", 0, 8000, hide_uncalled=False))
    assert len({r.query_name for r in got}) == n
    # an explicit Max gap wins over the request's (the cached scan's own params)
    with max_terminal_gap_for_request(500):
        assert len({r.query_name for r in ve._records(st, dataset, "chrT", 0, 8000, hide_uncalled=False,
                                                      max_terminal_gap=gap)}) == n


@pytest.mark.parametrize("gap", [200, 0])
def test_the_records_match_the_read_loaders_decision(tmp_path, gap):
    st, ds = _state(tmp_path)
    path = st.datasets[ds].paths[0]
    gone = window_gap_rejected(path, "chrT", 0, 8000, gap) if gap else frozenset()
    with max_terminal_gap_for_request(gap):
        kept = {r.query_name for r in ve._records(st, st.datasets[ds], "chrT", 0, 8000, hide_uncalled=False)}
    import pysam
    with pysam.AlignmentFile(path) as bam:
        every = {r.query_name for r in bam.fetch("chrT", 0, 8000) if not r.is_secondary}
    assert kept == every - {k[0] for k in gone}


def test_scan_identity_and_cache_key_carry_max_gap_off_its_default(tmp_path):
    st, ds = _state(tmp_path)
    keys, scan_keys = [], []
    for gap in (500, 200, 0):
        with max_terminal_gap_for_request(gap):
            params = ve.scan_params({})
        assert params.get("max_terminal_gap") == (None if gap == 500 else gap)
        keys.append(ve._entry_key(st, ds, "chrT", 0, 8000, params, ("s",)))
        scan_keys.append(ve.scan_key(ds, "chrT", 0, 8000, params, "id"))
    assert len(set(keys)) == 3 and len(set(scan_keys)) == 3
    assert "max-gap" not in scan_keys[0]             # default scan keys are unchanged


class _Client:
    """BrowserClient with no server: the settings snapshot is given."""

    def __new__(cls, settings, policy=None):
        from browser_client import BrowserClient
        b = BrowserClient.__new__(BrowserClient)
        b._read_policy = dict(policy or {})
        b._settings_snapshot = lambda: settings
        return b


@pytest.mark.parametrize("settings, policy, given, want", [
    ({"variants_state": {"read_query": {"max_terminal_gap": "200"}}}, None, {}, "200"),
    ({"variants_state": {"read_query": {}}}, None, {}, None),
    ({"variants_state": {"read_query": {"max_terminal_gap": "200"}}}, {"max_terminal_gap": 0}, {}, "0"),
    ({"variants_state": {"read_query": {}}}, None, {"max_terminal_gap": 300}, "300"),
    ({"variants_state": {"read_query": {"max_terminal_gap": "200"}}}, None, {"max_terminal_gap": 500}, None),
])
def test_the_python_variants_read_snapshot_carries_max_gap(settings, policy, given, want):
    b = _Client(settings, policy)
    reads = b._variants_reads(**given)
    assert reads["query"].get("max_terminal_gap") == want
    assert reads["max_terminal_gap"] == int(want or 500)


def test_a_bad_max_gap_is_refused():
    b = _Client({"variants_state": {"read_query": {}}})
    with pytest.raises(ValueError):
        b._variants_reads(max_terminal_gap=-1)
