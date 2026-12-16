"""Audit 63 B-M8: DAF-C read queries and Autozoom's read boundaries leave out records the signal filters hide."""
from __future__ import annotations

import pytest

from services.signal_evidence import signal_filters_for_request
from test_fix310_differences_signal import _signal_bam, HIDE

pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")


def test_autozoom_boundaries_follow_the_signal_filters(tmp_path):
    from live_lift_fixtures import MAT
    from services.bam_boundaries import get_read_boundaries_from_bam
    path = _signal_bam(tmp_path / "sig.bam", 3)
    assert len(get_read_boundaries_from_bam(path, MAT, 0, 100_000)) == 4
    with signal_filters_for_request(HIDE):
        assert len(get_read_boundaries_from_bam(path, MAT, 0, 100_000)) == 1


def test_dafc_reads_follow_the_signal_filters(tmp_path):
    from live_lift_fixtures import MAT
    from services.dafc_reads import query_bam_for_dafc
    path = _signal_bam(tmp_path / "sig.bam", 3)
    assert len(query_bam_for_dafc(path, MAT, 0, 100_000)) == 4
    with signal_filters_for_request(HIDE):
        assert [r.get("read_name") or r.get("name") or r.get("id") for r in query_bam_for_dafc(path, MAT, 0, 100_000)] == ["kept"]


def test_autozoom_with_no_reads_left_is_a_neutral_empty_result():
    """Codex r3 M1 / owner decision 2: the filters leaving the search region empty is an empty result in neutral
    words (the browser does not raise its error banner for it)."""
    from models.requests import AutozoomRequest
    from services.autozoom_endpoint import autozoom_from_boundaries
    out = autozoom_from_boundaries([], AutozoomRequest(dataset_ids=["d"], min_reads=5, distance=200), chrom="c",
                                   start=0, end=100, search_start=0, search_end=1000)
    assert out["empty"] is True and "current filters" in out["message"]


def test_autozoom_tells_a_file_it_cannot_read_from_a_filtered_empty_search(tmp_path):
    """Codex r4 M2: a missing BAM is an error naming the file, not 'No reads pass the current filters'."""
    from types import SimpleNamespace
    from models.requests import AutozoomRequest
    from services.autozoom_endpoint import autozoom_for_request
    from test_clustering_endpoint import FakeClusterState
    state = FakeClusterState()
    state.datasets["d"] = SimpleNamespace(data_type="bam", paths=[str(tmp_path / "gone.bam")])
    out = autozoom_for_request(state, AutozoomRequest(dataset_ids=["d"], min_reads=5, distance=200),
                               chrom="c", start=0, end=100)
    assert not out.get("empty") and "gone.bam" in out["message"]


def test_autozoom_names_an_unreadable_input_beside_readable_ones(tmp_path, monkeypatch):
    """Codex r5 M4: a merged dataset with one missing BAM still zooms on the readable one, and says which it skipped."""
    from types import SimpleNamespace
    from models.requests import AutozoomRequest
    from services import autozoom_endpoint
    from test_clustering_endpoint import FakeClusterState
    state = FakeClusterState()
    state.datasets["d"] = SimpleNamespace(data_type="bam", paths=["ok.bam", str(tmp_path / "gone.bam")])

    def boundaries(path, *a, errors=None, **k):
        if path == "ok.bam":
            return [(100, 900)] * 20
        errors.append("gone.bam: file not found")
        return []
    monkeypatch.setattr(autozoom_endpoint, "get_read_boundaries_from_bam", boundaries)
    out = autozoom_endpoint.autozoom_for_request(state, AutozoomRequest(dataset_ids=["d"], min_reads=5, distance=200),
                                                 chrom="c", start=300, end=600)
    assert "gone.bam" in out.get("warning", "")
