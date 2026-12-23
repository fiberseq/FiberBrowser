"""3.1.4 merge Codex #5, #8, #9: a DAF panel's CT / GA strand, which its read track applies, is applied by the zoomed-out
coverage (browser, headless figure, Python), the working-set export and the Variants SNP scans (3.2.1) too.
napa_ddda.bam (DddA) at chr19:47514500-47518500: Codex counted 1,714 CT and 1,459 GA of 3,173 reads."""
from __future__ import annotations

import pytest

from realpath_helpers import DEMO_BAM, state_client

V = dict(chrom="chr19", start=47514500, end=47518500)


def _track(client, strand=None):
    params = dict(V, dataset_id="demo", max_reads=1, min_footprints=0, hide_uncalled="false", spanning="false")
    if strand:
        params["strand"] = strand
    r = client.get("/api/reads/compact", params=params)
    assert r.status_code == 200, r.text
    return r.json()["total_overlapping"]


def _coverage(client, strand=None):
    params = dict(V, dataset_id="demo", bins=100, min_footprints=0, hide_uncalled="false", spanning="false")
    if strand:
        params["strand"] = strand
    r = client.get("/api/coverage", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_coverage_counts_the_panels_strand_as_its_read_track(standalone_app):
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, _state):
        both = _coverage(client)
        ct, ga = _coverage(client, "CT"), _coverage(client, "GA")
        assert both["reads"] == _track(client)
        assert ct["reads"] == _track(client, "CT") and ga["reads"] == _track(client, "GA")
        assert 0 < ct["reads"] < both["reads"] and 0 < ga["reads"] < both["reads"]
        assert max(ct["coverage"]) <= max(both["coverage"])
        assert client.get("/api/coverage", params=dict(V, strand="XX")).status_code == 422


def test_working_set_export_reads_the_panels_strand(standalone_app):
    """The working-set / footprint exports ask /api/reads/compact_all per strand: each dataset's reads of that strand,
    the read track's (ids equal), totals scaled as /api/reads/compact's."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, _state):
        base = dict(V, dataset_ids="demo", max_reads=0, min_footprints=0, hide_uncalled="false", spanning="false",
                    include_metaprofile="false")
        for strand in ("CT", "GA"):
            got = client.get("/api/reads/compact_all", params=dict(base, strand=strand)).json()["datasets"]["demo"]
            track = client.get("/api/reads/compact", params=dict(V, dataset_id="demo", max_reads=100000, min_footprints=0,
                                                                  hide_uncalled="false", spanning="false", strand=strand)).json()
            assert sorted(r["id"] for r in got["reads"]) == sorted(r["id"] for r in track["reads"])
        everything = client.get("/api/reads/compact_all", params=base).json()["datasets"]["demo"]["reads"]
        assert len(everything) > len(got["reads"])
        assert client.get("/api/reads/compact_all", params=dict(base, strand="XX")).status_code == 422


def test_python_and_headless_take_the_strand():
    import inspect
    from browser_client import BrowserClient
    for name in ("get_coverage", "get_all_reads", "get_all_reads_response"):
        assert "strand" in inspect.signature(getattr(BrowserClient, name)).parameters, name
    from services.figure.tracks import reads as fig_reads
    assert "strand=ctx.panel.strand" in inspect.getsource(fig_reads._draw_zoomed_out)
