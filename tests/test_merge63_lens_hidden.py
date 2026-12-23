"""Merge audit 63 Codex 321 r2 #6 (blocking): the hosted insertion lens and the lifted read inspector leave out the
reads hidden in their dataset (Hide read in any panel of it): never a carrier, a reference read or consensus input,
never an inspected row. Both routes take ``hidden_reads`` (a JSON list) and their cache keys carry it."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from insertion_fixtures import SITE, make_insertion_bam
from live_lift_fixtures import TARGET
from services import insertion_lens
from services.lift import differences as diff
from test_live_lift_differences import _all_reads_including_uncalled, evidence  # noqa: F401 - fixtures
from test_merge63_lift_differences_gap import _gap_bam

pytestmark = [pytest.mark.usefixtures("all_reads_including_uncalled"), pytest.mark.usefixtures("analyses_at_min_footprints_0")]


def _names(payload):
    return {r["id"] for r in payload["carriers"]} | {r["id"] for r in payload["reference"]}


def test_insertion_lens_leaves_out_hidden_reads(tmp_path, monkeypatch):
    fx = make_insertion_bam(tmp_path)
    state = SimpleNamespace(translate_chrom=lambda c: c, get_dataset=lambda _: SimpleNamespace(), fasta=None)
    monkeypatch.setattr(insertion_lens, "_dataset_bam_paths", lambda *_: ("d", [fx["bam"]], None))
    monkeypatch.setattr("services.plasmid_reconcile.contig_links", lambda *a, **k: None)
    kw = dict(chrom="chrT", pos=SITE, len_min=1000, consensus=False)
    shown = insertion_lens.insertion_lens_payload(state, **kw)
    carrier = sorted(r["id"] for r in shown["carriers"])[0]
    hidden = insertion_lens.insertion_lens_payload(state, hidden_reads=[carrier], **kw)
    assert carrier in _names(shown) and carrier not in _names(hidden)
    assert len(hidden["carriers"]) == len(shown["carriers"]) - 1
    assert insertion_lens.insertion_lens_payload(state, **kw) == shown      # the cache key carries it


def test_lifted_inspector_leaves_out_hidden_reads(evidence):
    state, ds, tmp = evidence
    ds.paths = [_gap_bam(tmp / "gap.bam")]
    from services.signal_evidence import max_terminal_gap_for_request

    def rows(**k):
        with max_terminal_gap_for_request(0):        # Max gap off: both reads shown (test_merge63_lift_differences_gap)
            return sorted(r["id"] for r in diff.difference_reads(state, ds, TARGET, 1100, 1101, **k)["rows"])
    assert rows() == ["far", "near"]
    assert rows(hidden_reads=["far"]) == ["near"]


def test_routes_take_hidden_reads():
    import inspect
    from routers.insertions import get_insertion_lens
    from routers.lift import lift_difference_reads
    assert "hidden_reads" in inspect.signature(get_insertion_lens).parameters
    assert "hidden_reads" in inspect.signature(lift_difference_reads).parameters


def test_insertions_in_view_count_without_hidden_reads_and_tiles_stay_whole(tmp_path):
    """The list's carriers follow Hide read; the shared tile cache never holds a hidden-filtered tile."""
    from services.background_work import ResultCache
    fx = make_insertion_bam(tmp_path)
    tiles = ResultCache(max_entries=64, ttl_s=60)
    kw = dict(min_len=1000, tile_cache=tiles)
    shown = insertion_lens.find_clusters([fx["bam"]], "chrT", SITE - 500, SITE + 500, **kw)
    lens = insertion_lens.build_lens([fx["bam"]], "chrT", pos=SITE, len_min=1000, consensus=False)
    carrier = sorted(r["id"] for r in lens["carriers"])[0]
    hidden = insertion_lens.find_clusters([fx["bam"]], "chrT", SITE - 500, SITE + 500, hidden_reads=[carrier], **kw)
    assert hidden[0]["carriers"] == shown[0]["carriers"] - 1
    assert insertion_lens.find_clusters([fx["bam"]], "chrT", SITE - 500, SITE + 500, **kw) == shown
    with insertion_lens.lens_read_scope(None, [carrier]):   # a tile filled inside a lens read scope is still whole
        fresh = ResultCache(max_entries=64, ttl_s=60)
        insertion_lens.find_clusters([fx["bam"]], "chrT", SITE - 500, SITE + 500, min_len=1000, tile_cache=fresh)
    assert insertion_lens.find_clusters([fx["bam"]], "chrT", SITE - 500, SITE + 500, min_len=1000, tile_cache=fresh) == shown
