"""Merge audit 63 Codex 321 r3 #2: the native Differences workspace follows Spanning reads only on the panel view: the
insertion split and the replacement (both-span) adapter keep the molecules whose primary spans it."""
import pytest

from test_merge63_insertion_list_filters_32 import REF, _bam
from services.signal_evidence import max_terminal_gap_for_request, read_filters_for_request

pytestmark = [pytest.mark.usefixtures("analyses_with_all_reads")]


@pytest.fixture
def native(tmp_path):
    from state.browser_state import BrowserState
    span = REF[0:500] + "T" * 100 + REF[500:1000]
    short = REF[300:500] + "T" * 100 + REF[500:700]
    _bam(tmp_path / "n.bam", [("a", 0, "500M100I500M", span, 0), ("b", 0, "500M100I500M", span, 0),
                              ("short", 300, "200M100I200M", short, 0)])
    st = BrowserState(None, None, None, None)
    st.add_dataset("N", str(tmp_path / "n.bam"), label="N")
    return st


def _carriers(out):
    return out["targets"][0]["counts"][0]


@pytest.mark.parametrize("target", [
    dict(target_id="i", target_type="geometry", chrom="chr3", ref_start=500, ref_end=500, alt_bp=100),
])
def test_the_native_workspace_follows_spanning_on_the_view(native, target):
    from services.differences import workspace
    ds = native.datasets["N"]
    kw = dict(chrom="chr3", start=100, end=900, target=target, analysis_scope="native_only")
    with max_terminal_gap_for_request(0):
        assert _carriers(workspace.inspect(native, ds, **kw)) == 3
        assert _carriers(workspace.inspect(native, ds, view=(100, 900), **kw)) == 3          # Spanning off
        with read_filters_for_request(spanning=True):
            assert _carriers(workspace.inspect(native, ds, view=(100, 900), **kw)) == 2


def test_native_bundles_keep_molecules_whose_primary_spans(native):
    from services.differences.projected_service import native_bundles
    from services.differences.projection import ProjectionBudget, ProjectionPolicy
    kw = dict(include_sequence=False, include_duplicates=False, budget=ProjectionBudget(ProjectionPolicy()))
    with max_terminal_gap_for_request(0):
        every, _r, _i = native_bundles(native, "N", "chr3", 100, 900, **kw)
        with read_filters_for_request(spanning=True):
            some, _r, _i = native_bundles(native, "N", "chr3", 100, 900, span=(100, 900), **kw)
    assert len(every) == 3 and sorted(v[0].molecule.raw_name for v in some.values()) == ["a", "b"]
