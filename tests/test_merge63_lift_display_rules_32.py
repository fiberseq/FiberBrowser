"""Merge audit 63 Codex 32 r3 #6, #7, #12: the lifted Differences paths judge membership as the lifted read track:
- #6 their display decodes apply Min footprint quality (a low-quality terminal footprint never rescues a run);
- #7 membership is per source record (a displayed supplementary never brings back its rejected primary), through the
  display filter;
- #12 with Spanning reads only, the inspector keeps the records whose lifted row covers the panel view."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from live_lift_fixtures import MAT, TARGET, make_record, write_bam
from services.lift import differences as diff
from services.signal_evidence import max_terminal_gap_for_request, read_filters_for_request
from test_live_lift_differences import _all_reads_including_uncalled, _u32, evidence  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("analyses_at_min_footprints_0")


def _bam(path):
    def records(h):
        tags = [("ns", _u32([100, 1300, 2000, 2850])), ("nl", _u32([100, 100, 100, 100])), ("MD", "3000")]
        short = [("ns", _u32([50, 150])), ("nl", _u32([30, 30])), ("MD", "300")]
        return [make_record(h, "long", MAT, 0, "3000M", tags=tags), make_record(h, "short", MAT, 1000, "300M", tags=short)]
    return write_bam(path, records)


def test_inspection_follows_spanning_on_the_panel_view(evidence):
    from services.lift.reads import displayed_lifted_rows
    state, ds, tmp = evidence
    ds.paths = [_bam(tmp / "span.bam")]
    with max_terminal_gap_for_request(0):
        rows = {r["id"]: r for r in displayed_lifted_rows(ds, TARGET, 0, 20_000)}
        lo, hi = rows["long"]["reference_start"], rows["long"]["reference_end"]
        pos = rows["short"]["reference_start"] + 100
        every = sorted(r["id"] for r in diff.difference_reads(state, ds, TARGET, pos, pos + 1)["rows"])
        assert every == ["long", "short"]
        view = (lo + 10, hi - 10)
        assert sorted(r["id"] for r in diff.difference_reads(state, ds, TARGET, pos, pos + 1, view=view)["rows"]) == every
        with read_filters_for_request(spanning=True):
            got = diff.difference_reads(state, ds, TARGET, pos, pos + 1, view=view)
            assert sorted(r["id"] for r in got["rows"]) == ["long"]


def test_display_decodes_apply_min_footprint_quality(evidence, monkeypatch):
    from services.lift import reads as lift_reads
    from services.lift.reads import displayed_lift_options
    with read_filters_for_request(min_fp_quality=30):
        assert displayed_lift_options()["min_fp_quality"] == 30
    seen = []
    real = lift_reads.lifted_reads_for_region
    monkeypatch.setattr(lift_reads, "lifted_reads_for_region", lambda *a, **k: seen.append(a[4]) or real(*a, **k))
    state, ds, tmp = evidence
    ds.paths = [_bam(tmp / "q.bam")]
    with read_filters_for_request(min_fp_quality=30), max_terminal_gap_for_request(500):
        lift_reads.displayed_lifted_rows(ds, TARGET, 0, 5000)
    assert seen and all(o.get("min_fp_quality") == 30 for o in seen)


def test_a_surviving_supplementary_never_brings_back_its_dropped_primary(monkeypatch):
    """Codex's #7 case: Max gap drops the primary's projected run; the supplementary's survives. The molecule is
    displayed, by its supplementary, but the primary record stays out of the cohort."""
    from services.differences import projected_service as ps
    from services.lift import reads as lift_reads
    from services.signal_evidence import request_max_terminal_gap
    sha_p, sha_s = "a" * 64, "b" * 64
    primary_row = {"id": "m", "source_path": "x.bam", "live_lift": {"record": f"{sha_p}:0"}}
    supp_row = {"id": "m", "source_path": "x.bam", "live_lift": {"record": f"{sha_s}:0", "source": {"supplementary": True}}}
    monkeypatch.setattr(lift_reads, "lifted_reads_for_region",
                        lambda *a, **k: [supp_row] if request_max_terminal_gap() > 0 else [primary_row, supp_row])
    ds = SimpleNamespace(id="d", paths=["x.bam"], live_lift=SimpleNamespace(settings=SimpleNamespace(
        molecule_group_map=lambda paths, did: {"x.bam": "g"})))
    with max_terminal_gap_for_request(500):
        shown = ps.display_molecules(ds, TARGET, 0, 100, names={"m"})
    assert ("g", "m") in shown
    assert shown.rejected == {sha_p}


def test_a_view_the_lift_refuses_is_left_unjudged_and_says_so(evidence, monkeypatch):
    from services.lift import reads as lift_reads
    from services.lift.live_lift import LiftRefused
    state, ds, tmp = evidence
    ds.paths = [_bam(tmp / "wide.bam")]

    def refuse(*a, **k):
        raise LiftRefused("Live lift: this view needs too many source bp; zoom in.")
    with max_terminal_gap_for_request(0):
        rows = {r["id"]: r for r in lift_reads.displayed_lifted_rows(ds, TARGET, 0, 20_000)}
        pos = rows["short"]["reference_start"] + 100
        monkeypatch.setattr(lift_reads, "displayed_lifted_rows", refuse)
        with read_filters_for_request(spanning=True):
            got = diff.difference_reads(state, ds, TARGET, pos, pos + 1, view=(0, 900_000))
    assert sorted(r["id"] for r in got["rows"]) == ["long", "short"]
    assert got["spanning_unjudged"] is True
