"""Merge audit 63 Codex 32 r3 #7 and #12 (workspace half), on real projections through projected_analysis:
- #7: a molecule shown by its supplementary keeps out the primary record whose projected run Max gap drops (the
  record digests the display decodes match the source alignments' own);
- #12: with Spanning reads only and the panel view given, the cohort is the molecules whose projected rows cover it."""
import pytest

from live_lift_fixtures import MAT, TARGET, make_record, write_bam
from test_live_lift_differences import _u32, evidence  # noqa: F401
from services.differences.projected_service import projected_analysis
from services.signal_evidence import max_terminal_gap_for_request, read_filters_for_request

pytestmark = [pytest.mark.usefixtures("analyses_at_min_footprints_0"), pytest.mark.usefixtures("all_reads_including_uncalled")]

T = dict(target_id="t", target_type="geometry", chrom=TARGET, ref_start=6010, ref_end=6010, alt_bp=100)
GOOD = [("ns", _u32([90, 1500, 3000, 4500, 5800])), ("nl", _u32([100] * 5)), ("MD", "6000")]
FAR = [("ns", _u32([4000, 5800])), ("nl", _u32([100, 100])), ("MD", "6000")]


def _split(state, ds, **kw):
    return projected_analysis(state, ds, feature="split", target=T, chrom=TARGET, start=5900, end=6500, **kw)


def test_a_surviving_supplementary_never_brings_back_its_dropped_primary(evidence, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds, tmp = evidence
    ds.paths = [write_bam(tmp / "s.bam", lambda h: [make_record(h, "m", MAT, 0, "6000M", tags=FAR),
                                                    make_record(h, "m", MAT, 0, "6000M", flag=2048, tags=GOOD)])]
    with max_terminal_gap_for_request(0):
        assert _split(state, ds)["scope"]["records"] == 2
    with max_terminal_gap_for_request(500):
        out = _split(state, ds)
    assert (out["scope"]["records"], out["scope"]["molecules"]) == (1, 1)    # the supplementary alone


def test_the_cohort_follows_spanning_on_the_panel_view(evidence, monkeypatch):
    from services.lift.reads import displayed_lifted_rows
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds, tmp = evidence
    short = [("ns", _u32([10, 300])), ("nl", _u32([100, 100])), ("MD", "600")]
    ds.paths = [write_bam(tmp / "v.bam", lambda h: [make_record(h, "long", MAT, 0, "6000M", tags=GOOD),
                                                    make_record(h, "short", MAT, 5700, "600M", tags=short)])]
    with max_terminal_gap_for_request(0):
        rows = {r["id"]: r for r in displayed_lifted_rows(ds, TARGET, 0, 20_000)}
        lo, hi = rows["long"]["reference_start"], rows["long"]["reference_end"]
        view = (lo + 100, hi - 100)
        assert rows["short"]["reference_start"] > view[0]
        assert _split(state, ds, view=view)["scope"]["molecules"] == 2        # Spanning off: every molecule
        with read_filters_for_request(spanning=True):
            assert _split(state, ds)["scope"]["molecules"] == 2               # no view: nothing judged
            out = _split(state, ds, view=view)
    assert out["scope"]["molecules"] == 1
    assert out["scope"]["not_displayed"] == 1


def test_the_workspace_passes_the_view_and_its_revision_names_spanning(evidence, monkeypatch):
    from services.differences import workspace
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds, _tmp = evidence
    seen = []
    monkeypatch.setattr(workspace, "projected_analysis", lambda *a, **k: seen.append(k.get("view")) or {"scope": {}})
    workspace.inspect(state, ds, chrom=TARGET, start=5900, end=6500, target=T, view=(100, 9000))
    with read_filters_for_request(spanning=True):
        workspace.inspect(state, ds, chrom=TARGET, start=5900, end=6500, target=T, view=(100, 9000))
        on = workspace._workspace_revision(state, [ds.id])
    assert seen == [None, (100, 9000)]
    assert on != workspace._workspace_revision(state, [ds.id])
