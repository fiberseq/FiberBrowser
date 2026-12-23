"""Merge audit 63 Codex 321 r2 #4 (blocking, projected half): the Differences workspace's lifted side follows Max gap
as the lifted read track does, on each projected run (compose._run_filter), never on the source alignment.

"near" has calls from its start to its end; "far" only 4 kb in, so its projected run starts 4 kb before a call: the
lifted track leaves it out at Max gap 500 and shows it with Max gap off. The projected split counts it exactly then."""
import pytest

from live_lift_fixtures import MAT, TARGET, make_record, write_bam
from test_live_lift_differences import _u32, evidence  # noqa: F401
from services.differences.projected_service import projected_analysis
from services.signal_evidence import max_terminal_gap_for_request

pytestmark = [pytest.mark.usefixtures("analyses_at_min_footprints_0"), pytest.mark.usefixtures("all_reads_including_uncalled")]

TARGET_INS = dict(target_id="frozen-insertion", target_type="geometry", chrom=TARGET, ref_start=6010, ref_end=6010, alt_bp=100)


def _molecules(state, ds, gap):
    with max_terminal_gap_for_request(gap):
        out = projected_analysis(state, ds, feature="split", target=TARGET_INS, chrom=TARGET, start=5900, end=6500)
    return out["targets"][0]["calls_by_molecule"]


def test_projected_split_counts_what_the_lifted_track_shows(evidence, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds, tmp = evidence
    calls = [("ns", _u32([90, 1500, 3000, 4500, 5800])), ("nl", _u32([100, 100, 100, 100, 100]))]
    far = [("ns", _u32([4000, 5800])), ("nl", _u32([100, 100]))]
    ds.paths = [write_bam(tmp / "gap.bam", lambda h: [make_record(h, "near", MAT, 0, "6000M", tags=[*calls, ("MD", "6000")]),
                                                      make_record(h, "far", MAT, 0, "6000M", tags=[*far, ("MD", "6000")])])]
    assert len(_molecules(state, ds, 0)) == 2
    assert len(_molecules(state, ds, 500)) == 1
    assert len(_molecules(state, ds, 5000)) == 2


def test_membership_is_asked_by_name_and_misses_are_counted(evidence, monkeypatch):
    from services.differences.projected_service import display_molecules
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds, tmp = evidence
    calls = [("ns", _u32([90, 1500, 3000, 4500, 5800])), ("nl", _u32([100, 100, 100, 100, 100]))]
    far = [("ns", _u32([4000, 5800])), ("nl", _u32([100, 100]))]
    ds.paths = [write_bam(tmp / "gap.bam", lambda h: [make_record(h, "near", MAT, 0, "6000M", tags=[*calls, ("MD", "6000")]),
                                                      make_record(h, "far", MAT, 0, "6000M", tags=[*far, ("MD", "6000")])])]
    with max_terminal_gap_for_request(500):
        assert {q for _g, q in display_molecules(ds, TARGET, 5900, 6500, names={"near", "far"})} == {"near"}
        assert display_molecules(ds, TARGET, 5900, 6500, names={"far"}) == set()
        out = projected_analysis(state, ds, feature="split", target=TARGET_INS, chrom=TARGET, start=5900, end=6500)
    assert out["scope"]["not_displayed"] == 1
