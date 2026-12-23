"""Merge audit 63 Codex 321 r3 #10: lifted Differences judge Min footprints on every lifted row, a QC-fail record shown
by choice too, as the read track's viewport step does (count_footprints), at Max gap 500 and 0."""
import pytest

from live_lift_fixtures import MAT, TARGET, make_record, write_bam
from test_live_lift_differences import _u32, evidence  # noqa: F401
from services.differences.projected_service import projected_analysis
from services.lift import differences as diff
from services.signal_evidence import max_terminal_gap_for_request, min_footprints_for_request, read_policy_for_request

pytestmark = pytest.mark.usefixtures("all_reads_including_uncalled")

T = dict(target_id="t", target_type="geometry", chrom=TARGET, ref_start=6010, ref_end=6010, alt_bp=100)
GOOD = [("ns", _u32([90, 1500, 3000, 4500, 5800])), ("nl", _u32([100] * 5)), ("MD", "6000")]
FEW = [("ns", _u32([90, 5800])), ("nl", _u32([100, 100])), ("MD", "6000")]


@pytest.mark.parametrize("gap", [500, 0])
def test_a_shown_qcfail_record_below_min_footprints_stays_out(evidence, monkeypatch, gap):
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds, tmp = evidence
    ds.paths = [write_bam(tmp / "q.bam", lambda h: [make_record(h, "good", MAT, 0, "6000M", tags=GOOD),
                                                    make_record(h, "qc", MAT, 0, "6000M", flag=0x200, tags=FEW)])]
    with max_terminal_gap_for_request(gap), read_policy_for_request(False, True):
        with min_footprints_for_request(0):
            assert _split_n(state, ds) == 2
        with min_footprints_for_request(5):
            assert _split_n(state, ds) == 1
            rows = diff.difference_reads(state, ds, TARGET, 3000, 3001)["rows"]
            assert sorted({r["id"] for r in rows}) == ["good"]


def _split_n(state, ds):
    return projected_analysis(state, ds, feature="split", target=T, chrom=TARGET, start=5900, end=6500,
                              include_qcfail=True)["scope"]["molecules"]
