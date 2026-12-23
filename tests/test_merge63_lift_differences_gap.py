"""Merge audit 63 Codex 321 r1/r2 #3 (blocking): lifted difference inspection follows Max gap the way the lifted read
track does, on each projected run (compose._run_filter), never on the source alignment.

A record whose only footprints lie 2.4 kb into it has a 2.4 kb leading gap after projection: the lifted track leaves it
out at Max gap 500 and shows it with Max gap off. Inspection lists it exactly when the track shows it (no observation
without an admitted projected row). A record the track keeps is listed at every Max gap."""
from __future__ import annotations

import pytest

from live_lift_fixtures import MAT, TARGET, make_record, write_bam
from services.lift import differences as diff
from services.signal_evidence import max_terminal_gap_for_request
from test_live_lift_differences import _all_reads_including_uncalled, _u32, evidence  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("analyses_at_min_footprints_0")


def _gap_bam(path):
    def records(h):
        near = [("ns", _u32([100, 1300, 2000, 2850])), ("nl", _u32([100, 100, 100, 100])), ("MD", "3000")]
        far = [("ns", _u32([2400, 2600])), ("nl", _u32([100, 100])), ("MD", "3000")]
        return [make_record(h, "near", MAT, 0, "3000M", tags=near), make_record(h, "far", MAT, 0, "3000M", tags=far)]
    return write_bam(path, records)


def _ids(state, ds, gap):
    with max_terminal_gap_for_request(gap):
        return sorted(r["id"] for r in diff.difference_reads(state, ds, TARGET, 1100, 1101)["rows"])


def test_inspection_lists_what_the_lifted_track_shows_under_max_gap(evidence):
    state, ds, tmp = evidence
    ds.paths = [_gap_bam(tmp / "gap.bam")]
    assert _ids(state, ds, 0) == ["far", "near"]          # Max gap off: both shown, both listed
    assert _ids(state, ds, 500) == ["near"]               # the projected run of "far" starts 2.4 kb before a call
    assert _ids(state, ds, 3000) == ["far", "near"]
