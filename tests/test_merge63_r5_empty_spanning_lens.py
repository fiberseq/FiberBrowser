"""Merge audit 63 Codex 321 r4 #4: with Spanning reads only, a lifted inspection whose view no molecule spans is an
empty cohort, not a stale snapshot: its lens answers with no carriers and no reference reads (never
``stale_call_snapshot``), so Compare and the Differences workspace go on."""
import pytest

from live_lift_fixtures import MAT, TARGET, make_record, write_bam
from test_live_lift_differences import _u32, evidence  # noqa: F401
from services.signal_evidence import max_terminal_gap_for_request, read_filters_for_request

pytestmark = [pytest.mark.usefixtures("analyses_at_min_footprints_0"), pytest.mark.usefixtures("all_reads_including_uncalled")]

T = dict(target_id="t", target_type="geometry", chrom=TARGET, ref_start=6010, ref_end=6010, alt_bp=100)
GOOD = [("ns", _u32([90, 1500, 3000, 4500, 5800])), ("nl", _u32([100] * 5)), ("MD", "6000")]


def test_an_empty_spanning_cohort_has_an_empty_lens(evidence, monkeypatch):
    from services.differences import workspace
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds, tmp = evidence
    ds.paths = [write_bam(tmp / "e.bam", lambda h: [make_record(h, "long", MAT, 0, "6000M", tags=GOOD)])]
    kw = dict(chrom=TARGET, start=5000, end=7000)
    with max_terminal_gap_for_request(0), read_filters_for_request(spanning=True):
        calls = workspace.inspect(state, ds, target=T, view=(0, 50_000), analysis_scope="lifted_only", **kw)
        assert not calls.get("status"), calls
        lens = workspace.lens(state, ds, target=calls["targets"][0]["target"], frozen_calls=calls, **kw)
    assert lens.get("status") != "unavailable" and lens.get("reason") != "stale_call_snapshot", lens
    assert not lens.get("carriers") and not lens.get("reference")
