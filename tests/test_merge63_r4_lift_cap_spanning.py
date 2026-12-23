"""Merge audit 63 Codex 321 r3 #12: with Spanning reads only, the inspection judges records on the panel view before
its 500-record cap: 500 earlier, shorter records never take the cap from the one that spans the view."""
import pytest

from live_lift_fixtures import MAT, TARGET, make_record, write_bam
from test_live_lift_differences import evidence  # noqa: F401
from services.lift import differences as diff
from services.signal_evidence import max_terminal_gap_for_request, read_filters_for_request

pytestmark = [pytest.mark.usefixtures("analyses_at_min_footprints_0"), pytest.mark.usefixtures("all_reads_including_uncalled")]


def test_the_cap_holds_spanning_records(evidence):
    from services.lift.reads import displayed_lifted_rows
    state, ds, tmp = evidence
    ds.paths = [write_bam(tmp / "deep.bam", lambda h: [make_record(h, f"s{i:03d}", MAT, 0, "3200M") for i in range(500)]
                          + [make_record(h, "long", MAT, 1000, "5000M")])]
    with max_terminal_gap_for_request(0):
        rows = {r["id"]: r for r in displayed_lifted_rows(ds, TARGET, 0, 20_000, names={"long", "s000"})}
        view = (rows["long"]["reference_start"] + 10, rows["long"]["reference_end"] - 10)
        pos = rows["s000"]["reference_end"] - 300
        plain = diff.difference_reads(state, ds, TARGET, pos, pos + 1)
        assert plain["capped"] and "long" not in {r["id"] for r in plain["rows"]}
        with read_filters_for_request(spanning=True):
            got = diff.difference_reads(state, ds, TARGET, pos, pos + 1, view=view)
    assert {r["id"] for r in got["rows"]} == {"long"}
    assert not got["capped"]
